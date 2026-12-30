"""Core's side of the conversations boundary: the ports, implemented and registered, and the hooks core fills in.

:mod:`specivo.conversations` asks core everything through seven ports
(:mod:`specivo.conversations.ports`); this module answers them from core's
services and models and registers them with :func:`install`, which runs on
import. The web app imports it at start-up; any other entry point (a worker,
a script, a test) gets it on the first port call, because the conversations
package loads this module when nothing is registered yet.

Importing it also registers what core plugs into conversations: the meeting
policy (:mod:`specivo.services.meeting_conversation`) and the passage link
hooks (:mod:`specivo.services.passage_link_hooks`).

- :class:`CoreProjectAccess`: the acting principal, the viewers of a write
  (the actor and the person an agent acts for), the projects each of them may
  open conversations of a kind in (``view_meetings`` or
  ``view_conversations`` with the module on, within the API key's project
  limit), who may open a project's at all, module state, one permission, the
  "on behalf of" guard of a write.
- :class:`CorePeople`: display names as a reader may list them (who did
  something in a project only to readers inside it), the
  candidates of speaker matching, and the external participant directory.
- :class:`CoreTargets`: issue and wiki page visibility, edit rights and display.
- :class:`CoreProjectFacts`: key, search language and state of projects, their
  rules for requests with their working hours, and who the recording notice names.
- :class:`CoreClients`: the clients of a project (``specivo.services.client_access``).
- :class:`~specivo.services.conversation_embeddings.CoreEmbeddingModels`: the
  queue of search chunks to embed.
- :class:`~specivo.services.conversation_journal.CoreJournal`: audit rows and
  live events of chats.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from typing import Any

from sqlalchemy import String, cast, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import api as conversations
from specivo.core.exceptions import NotFoundError
from specivo.core.sql_ids import id_in
from specivo.models.agent_session import AgentSession
from specivo.models.auth import ApiKey
from specivo.models.issue import Issue
from specivo.models.meeting import MODULE_MEETINGS, ExternalParticipant
from specivo.models.member import Member
from specivo.models.project import PROJECT_STATUS_ACTIVE, EnabledModule, Project
from specivo.models.user import User
from specivo.models.user_group import UserGroupMember
from specivo.schemas.meeting import ClientRefOut, ExternalParticipantOut, ParticipantUserOut
from specivo.services import (
    acting_principal,
    client_access,
    conversation_notice,
    meeting_access,
    meeting_participants,
    nameable_users,
)
from specivo.services.anonymous_user_service import real_users_clause
from specivo.services.api_key_scope import acts_as_admin, current_project_scope, is_global_admin
from specivo.services.conversation_embeddings import CoreEmbeddingModels
from specivo.services.conversation_journal import CoreJournal
from specivo.services.conversation_request_settings import instance_timezone, request_rules
from specivo.services.conversation_retention import SETTING as RETENTION_SETTING
from specivo.services.conversation_retention import retention_days
from specivo.services.entity_link_types import ISSUE
from specivo.services.external_participant_service import (
    ExternalParticipantService,
    key_share_locked,
    lock_guest_changes,
    visible_clause,
)
from specivo.services.meeting_link_service import describe_items, target_project, visible_items
from specivo.services.permission_service import (
    Permission,
    check_module_permission,
    check_permission,
    clear_role_cache,
    is_module_enabled,
)
from specivo.services.project_readers import audience, audiences, granting_project_ids
from specivo.services.user_listing import visible_users_clause

#: The module of each kind of conversation, and the permission to open one.
_VIEW: dict[str, tuple[str, Permission]] = {
    conversations.KIND_MEETING: (MODULE_MEETINGS, Permission.VIEW_MEETINGS),
    conversations.KIND_CHAT: (conversations.MODULE, Permission.VIEW_CONVERSATIONS),
    conversations.KIND_EMAIL: (conversations.MODULE, Permission.VIEW_CONVERSATIONS),
}

_externals = ExternalParticipantService()
#: The core rows conversations name by id (``conversations.api.REF_*``), by their key column.
_REFERENCED: dict[str, Any] = {
    conversations.REF_USER: User.id,
    conversations.REF_API_KEY: ApiKey.id,
    conversations.REF_AGENT_SESSION: AgentSession.id,
    conversations.REF_EXTERNAL_PARTICIPANT: ExternalParticipant.id,
    conversations.REF_ISSUE: Issue.id,
}


def bot_accounts() -> tuple[Any, ...]:
    """The conditions on an account a chat source can be given: an active service account, and no administrator."""
    return User.is_service_account, User.status == "active", User.is_admin.is_(False)


def _view_of(kind: str) -> tuple[str, Permission]:
    view = _VIEW.get(kind)
    if view is None:
        raise KeyError(f"no module for conversations of kind {kind!r}")
    return view


class CoreProjectAccess:
    """See the module docstring."""

    def principal(self, actor: User) -> conversations.Principal | None:
        found = acting_principal.principal_for(actor.id)
        if found is None:
            return None
        return conversations.Principal(
            api_key_id=found.api_key_id,
            agent_session_id=found.agent_session_id,
            on_behalf_of_id=found.on_behalf_of_id,
            autonomous=found.autonomous,
        )

    def in_browser(self, actor: User) -> bool:
        return acting_principal.in_browser(actor.id)

    def is_instance_admin(self, actor: User) -> bool:
        return is_global_admin(actor)

    async def viewers(self, session: AsyncSession, actor: User) -> list[User]:
        return await nameable_users.viewers(session, actor)

    async def grants(self, session: AsyncSession, actor: User, kind: str) -> list[conversations.Grant]:
        module, permission = _view_of(kind)
        grants = [await self._grant(session, actor, module, permission)]
        principal = acting_principal.principal_for(actor.id)
        if principal is not None and principal.acts_for_someone_else:
            # Read afresh: a check repeated under a lock must see a changed status.
            person = await session.get(User, principal.on_behalf_of_id, populate_existing=True)
            if person is None or person.status != "active" or person.is_system_principal:
                grants.append(conversations.Grant(int(principal.on_behalf_of_id or 0), frozenset()))
            else:
                grants.append(await self._grant(session, person, module, permission))
        return grants

    async def own_grant(self, session: AsyncSession, actor: User, kind: str) -> conversations.Grant:
        with acting_principal.for_refusal_audit(actor):
            return await self._grant(session, actor, *_view_of(kind))

    async def _grant(
        self, session: AsyncSession, user: User, module: str, permission: Permission
    ) -> conversations.Grant:
        """The projects with *module* on where *user* holds *permission*, within the key's limit."""
        admin = acts_as_admin(user)
        if admin:
            granted = set(await session.scalars(select(EnabledModule.project_id).where(EnabledModule.name == module)))
        else:
            granted = await granting_project_ids(session, user, permission)
        scope = current_project_scope()
        if scope is not None:
            granted &= set(scope.project_ids)
        return conversations.Grant(user.id, frozenset(granted), admin)

    async def audience(
        self, session: AsyncSession, project_id: int, kind: str, permission: str | None = None
    ) -> conversations.Audience:
        module, view = _view_of(kind)
        admins, holders = await audience(session, project_id, module, Permission(permission) if permission else view)
        return conversations.Audience(frozenset(admins), frozenset(holders))

    async def audiences(
        self, session: AsyncSession, project_ids: set[int], kind: str
    ) -> dict[int, conversations.Audience]:
        module, view = _view_of(kind)
        admins, holders = await audiences(session, project_ids, module, view)
        admin_ids = frozenset(admins)
        return {
            project_id: conversations.Audience(admin_ids, frozenset(users)) for project_id, users in holders.items()
        }

    async def require_write(self, session: AsyncSession, actor: User, project_id: int, permission: str) -> None:
        await acting_principal.require(session, actor, permission, project_id, [])

    async def person_allows(self, session: AsyncSession, actor: User, project_id: int, permission: str) -> bool:
        return await acting_principal.person_refusal(session, actor, permission, project_id) is None

    async def audit_person_refusal(self, session: AsyncSession, actor: User, project_id: int, permission: str) -> None:
        principal = acting_principal.principal_for(actor.id)
        if principal is None or not principal.acts_for_someone_else:
            return
        await acting_principal.audit_refusal(
            session, actor, principal, permission, project_id, acting_principal.CODE_NOT_PERMITTED
        )

    def person_refusal(self) -> Exception:
        return acting_principal.refusal_error(acting_principal.CODE_NOT_PERMITTED)

    async def refresh_write_actor(self, session: AsyncSession, actor: User) -> User:
        return await meeting_access.refresh_write_actor(session, actor, conversations.conversation_not_found)

    async def require_person(self, session: AsyncSession, actor: User) -> None:
        principal = acting_principal.principal_for(actor.id)
        if principal is not None:
            await acting_principal.require_active_person(session, actor, principal)

    def forget_cached(self, session: AsyncSession) -> None:
        clear_role_cache(session)

    async def module_enabled(self, session: AsyncSession, project_id: int, kind: str) -> bool:
        return await is_module_enabled(session, project_id, _view_of(kind)[0])

    async def lock_project(self, session: AsyncSession, project_id: int) -> bool:
        found = await session.scalar(
            select(Project.id)
            .where(Project.id == project_id, Project.deleting_at.is_(None))
            .with_for_update(read=True, key_share=True)
        )
        return found is not None

    async def has_permission(self, session: AsyncSession, actor: User, project_id: int, permission: str) -> bool:
        return await check_permission(actor, project_id, permission, session)

    async def account_holds(self, session: AsyncSession, user_id: int, project_id: int, permission: str) -> bool:
        account = await session.get(User, user_id, populate_existing=True)
        return account is not None and await acting_principal.account_holds(session, account, permission, project_id)


def _collapsed(column: Any) -> ColumnElement[str]:
    """*column* lower-cased with its whitespace collapsed: the SQL side of ``normalize_label`` (casefold aside)."""
    return func.lower(func.regexp_replace(func.btrim(column), r"\s+", " ", "g"))


async def _listable(session: AsyncSession, viewers: Sequence[User], *conditions: Any) -> list[ColumnElement[bool]]:
    """Conditions over ``users``: *conditions*, active, real, no service account, listable by every viewer."""
    where = [*conditions, User.status == "active", User.is_service_account.is_(False), real_users_clause()]
    for viewer in viewers:
        clause = await visible_users_clause(session, viewer)
        if clause is not None:
            where.append(clause)
    return where


def _is_project_member(project_id: Any, user_id: Any) -> ColumnElement[bool]:
    """Whether *user_id* (a column) is a member of the project (an id or a column), by itself or through a group."""
    direct = exists(select(Member.id).where(Member.project_id == project_id, Member.user_id == user_id))
    via_group = exists(
        select(Member.id)
        .join(UserGroupMember, UserGroupMember.group_id == Member.group_id)
        .where(Member.project_id == project_id, UserGroupMember.user_id == user_id)
    )
    return or_(direct, via_group)


class CorePeople:
    """See the module docstring."""

    async def people_out(
        self, session: AsyncSession, reader: User, user_ids: set[int]
    ) -> dict[int, ParticipantUserOut]:
        return await meeting_participants.people_out(session, reader, user_ids)

    async def actors_out(
        self, session: AsyncSession, reader: User, project_id: int, user_ids: set[int]
    ) -> dict[int, ParticipantUserOut]:
        return await meeting_participants.actors_out(session, reader, project_id, user_ids)

    async def lock_users(self, session: AsyncSession, user_ids: Iterable[int], *, wait: bool = True) -> set[int]:
        wanted = sorted({int(uid) for uid in user_ids})
        if not wanted:
            return set()
        rows = await session.scalars(
            select(User.id)
            .where(User.id.in_(wanted))
            .order_by(User.id)
            .with_for_update(read=True, key_share=True, skip_locked=not wait)
        )
        return set(rows)

    async def persons_of(self, session: AsyncSession, user_ids: Iterable[int]) -> dict[int, int]:
        rows = await session.execute(
            select(User.id, User.works_for_id).where(
                id_in(User.id, set(user_ids)), User.is_service_account, User.works_for_id.is_not(None)
            )
        )
        return {agent: person for agent, person in rows.tuples() if person is not None}

    async def may_be_bot(self, session: AsyncSession, user_id: int) -> bool:
        return await session.scalar(select(User.id).where(User.id == user_id, *bot_accounts())) is not None

    async def existing_ids(self, session: AsyncSession, kind: str, ids: Iterable[int]) -> set[int]:
        wanted = sorted(set(ids))
        if not wanted:
            return set()
        key = _REFERENCED[kind]
        return set(await session.scalars(select(key).where(key.in_(wanted))))

    async def listable_user_ids(self, session: AsyncSession, viewers: Sequence[User], user_ids: set[int]) -> set[int]:
        if not user_ids:
            return set()
        where = await _listable(session, viewers, User.id.in_(sorted(user_ids)))
        return set(await session.scalars(select(User.id).where(*where)))

    async def find_user(
        self, session: AsyncSession, viewers: Sequence[User], *, user_id: int | None, login: str | None
    ) -> int | None:
        condition = User.id == user_id if user_id is not None else func.lower(User.login) == (login or "").lower()
        found = await session.scalar(select(User.id).where(*await _listable(session, viewers, condition)))
        return int(found) if found is not None else None

    async def display_name(self, session: AsyncSession, user_id: int) -> str:
        return (await session.scalars(select(User.display_name).where(User.id == user_id))).one()

    async def project_members(self, session: AsyncSession, project_id: int, user_ids: Iterable[int]) -> set[int]:
        wanted = sorted(set(user_ids))
        if not wanted:
            return set()
        rows = await session.scalars(
            select(User.id).where(
                User.id.in_(wanted), *await _listable(session, ()), _is_project_member(project_id, User.id)
            )
        )
        return set(rows)

    async def memberships(
        self, session: AsyncSession, project_ids: Iterable[int], user_ids: Iterable[int]
    ) -> set[tuple[int, int]]:
        projects, users = set(project_ids), set(user_ids)
        if not projects or not users:
            return set()
        rows = await session.execute(
            select(Project.id, User.id)
            .join(User, _is_project_member(Project.id, User.id))
            .where(id_in(Project.id, projects), id_in(User.id, users), *await _listable(session, ()))
        )
        return {(project_id, user_id) for project_id, user_id in rows}

    async def user_candidates(
        self,
        session: AsyncSession,
        project_id: int,
        viewers: Sequence[User],
        names: set[str],
        on_roster: conversations.RosterClause,
    ) -> list[conversations.Candidate]:
        is_participant = on_roster(User.id)
        named = or_(_collapsed(User.display_name).in_(names), func.lower(User.login).in_(names))
        where = await _listable(session, viewers, or_(is_participant, _is_project_member(project_id, User.id)), named)
        rows = await session.execute(
            select(User.id, User.login, User.display_name, is_participant).where(*where).order_by(User.id)
        )
        return [conversations.Candidate(("user", uid), name, login, bool(p)) for uid, login, name, p in rows.all()]

    async def lock_external_changes(self, session: AsyncSession, project_id: int) -> None:
        await lock_guest_changes(session, project_id)

    async def external_candidates(
        self,
        session: AsyncSession,
        project_id: int,
        viewers: Sequence[User],
        on_roster: conversations.RosterClause,
        *,
        ids: set[int] | None = None,
        names: set[str] | None = None,
        hold: bool = True,
    ) -> list[conversations.Candidate]:
        if hold:
            await lock_guest_changes(session, project_id)
        is_participant = on_roster(ExternalParticipant.id)
        stmt = select(ExternalParticipant.id, ExternalParticipant.name, is_participant).where(
            ExternalParticipant.project_id == project_id
        )
        if ids is not None:
            stmt = stmt.where(ExternalParticipant.id.in_(sorted(ids)))
        if names is not None:
            stmt = stmt.where(func.lower(ExternalParticipant.name).in_(sorted(names)))
        for viewer in viewers:
            stmt = stmt.where(await visible_clause(session, viewer))
        stmt = stmt.order_by(ExternalParticipant.id)
        rows = await session.execute(key_share_locked(stmt) if hold else stmt)
        return [conversations.Candidate(("external", eid), name, None, bool(p)) for eid, name, p in rows.all()]

    async def hold_externals(self, session: AsyncSession, project_id: int, ids: Iterable[int]) -> set[int]:
        await lock_guest_changes(session, project_id)
        stmt = select(ExternalParticipant.id).where(
            ExternalParticipant.project_id == project_id, ExternalParticipant.id.in_(sorted(set(ids)))
        )
        return set(await session.scalars(key_share_locked(stmt.order_by(ExternalParticipant.id))))

    async def prune_externals(self, session: AsyncSession, project_id: int, ids: Sequence[int]) -> None:
        await _externals.prune_orphans(session, project_id, ids)

    async def externals_by_ids(
        self, session: AsyncSession, project_id: int, ids: Sequence[int], actor: User
    ) -> set[int]:
        return set(await _externals.by_ids(session, project_id, ids, actor))

    async def find_or_create_external(
        self, session: AsyncSession, project_id: int, name: str, actor: User, viewers: Sequence[User]
    ) -> int:
        return (await _externals.find_or_create(session, project_id, name, actor, viewers)).id

    async def users_named(self, session: AsyncSession, viewers: Sequence[User], name: str) -> set[int]:
        wanted = " ".join(name.split()).lower()
        named = or_(_collapsed(User.display_name) == wanted, func.lower(User.login) == wanted)
        clauses = [await visible_users_clause(session, viewer) for viewer in viewers]
        stmt = select(User.id).where(named, real_users_clause(), *(c for c in clauses if c is not None))
        return set(await session.scalars(stmt))

    async def externals_named(self, session: AsyncSession, viewers: Sequence[User], name: str) -> set[int]:
        stmt = select(ExternalParticipant.id).where(func.lower(ExternalParticipant.name) == name.strip().lower())
        for viewer in viewers:
            stmt = stmt.where(await visible_clause(session, viewer))
        return set(await session.scalars(stmt))

    async def externals_out(self, session: AsyncSession, ids: Iterable[int]) -> dict[int, ExternalParticipantOut]:
        # One query even for no ids, so a list's query count does not depend on what its rows name.
        wanted = sorted(set(ids))
        rows = await session.scalars(select(ExternalParticipant).where(ExternalParticipant.id.in_(wanted)))
        return {row.id: ExternalParticipantOut.model_validate(row) for row in rows}

    async def usable_ids(self, session: AsyncSession, actor: User, user_ids: set[int]) -> set[int]:
        return await nameable_users.usable_by_viewers(session, actor, user_ids)

    async def nameable_ids(self, session: AsyncSession, actor: User, user_ids: set[int]) -> set[int]:
        return set(await nameable_users.listable_by_viewers(session, actor, user_ids))


class CoreTargets:
    """See the module docstring."""

    async def visible(
        self, session: AsyncSession, actor: User, items: Sequence[conversations.TargetItem]
    ) -> set[conversations.TargetItem]:
        return await visible_items(session, actor, list(items))

    async def editable(
        self, session: AsyncSession, actor: User, items: Sequence[conversations.TargetItem]
    ) -> set[conversations.TargetItem]:
        viewers = await nameable_users.viewers(session, actor)
        allowed = set(items)
        for viewer in viewers:
            allowed &= await visible_items(session, viewer, sorted(allowed))
        editable: set[conversations.TargetItem] = set()
        for kind, target_id in sorted(allowed):
            try:
                project_id = await target_project(session, kind, target_id)
            except NotFoundError:
                continue
            permission = Permission.EDIT_ISSUES if kind == ISSUE else Permission.MANAGE_WIKI
            if all([await check_module_permission(session, v, project_id, permission) for v in viewers]):
                editable.add((kind, target_id))
        return editable

    async def described(
        self, session: AsyncSession, actor: User, items: Sequence[conversations.TargetItem]
    ) -> dict[conversations.TargetItem, conversations.TargetRef]:
        if not items:
            return {}
        nodes = await describe_items(session, await self.visible(session, actor, items))
        return {item: conversations.TargetRef(node.ref, node.title, node.url or "") for item, node in nodes.items()}


class CoreProjectFacts:
    """See the module docstring."""

    async def facts(self, session: AsyncSession, project_ids: Iterable[int]) -> dict[int, conversations.ProjectFact]:
        ids = sorted(set(project_ids))
        if not ids:
            return {}
        rows = await session.execute(
            select(Project.id, Project.key, Project.fts_language, Project.status).where(Project.id.in_(ids))
        )
        return {
            pid: conversations.ProjectFact(
                id=pid, key=key, search_language=language, active=status == PROJECT_STATUS_ACTIVE
            )
            for pid, key, language, status in rows.all()
        }

    async def search_config(self, session: AsyncSession, project_id: int) -> str:
        return str(await session.scalar(select(cast(func.specivo_fts_config(project_id), String))))

    async def request_rules(
        self, session: AsyncSession, project_ids: Iterable[int]
    ) -> dict[int, conversations.RequestRules]:
        ids = sorted(set(project_ids))
        rows = await session.execute(select(Project.id, Project.settings).where(Project.id.in_(ids)))
        stored: dict[int, dict[str, Any] | None] = dict(rows.tuples().all())
        timezone = await instance_timezone(session)
        return {project_id: request_rules(stored.get(project_id), timezone) for project_id in ids}

    async def retention_days(self, session: AsyncSession, project_ids: Collection[int] | None = None) -> dict[int, int]:
        asked = select(Project.id, Project.settings).where(Project.settings.has_key(RETENTION_SETTING))
        if project_ids is not None:
            asked = asked.where(Project.id.in_(sorted(project_ids)))
        found = {pid: retention_days(settings) for pid, settings in (await session.execute(asked)).tuples()}
        return {pid: days for pid, days in found.items() if days is not None}

    async def notice_details(self, session: AsyncSession) -> dict[str, str | None]:
        return await conversation_notice.read_details(session)


class CoreClients:
    """See the module docstring."""

    async def refs(self, session: AsyncSession, project_id: int, client_ids: Iterable[int]) -> dict[int, ClientRefOut]:
        return await client_access.client_refs(session, project_id, client_ids)

    async def may_choose(
        self, session: AsyncSession, actor: User, project_id: int, client_id: int, current: int | None = None
    ) -> bool:
        return await client_access.may_choose(session, actor, project_id, client_id, current)

    async def find(self, session: AsyncSession, actor: User, key: str) -> tuple[int, set[int]] | None:
        return await client_access.find_for_viewers(session, await nameable_users.viewers(session, actor), key)

    async def attended(
        self, session: AsyncSession, client_id: int, project_ids: Iterable[int]
    ) -> conversations.ClientAttendance:
        return await client_access.attended(session, client_id, project_ids)


def install() -> None:
    """Register core's ports, the meeting policy, link and outcome hooks, series memory, speech jobs (idempotent)."""
    conversations.register_ports(
        access=CoreProjectAccess(),
        people=CorePeople(),
        targets=CoreTargets(),
        facts=CoreProjectFacts(),
        journal=CoreJournal(),
        clients=CoreClients(),
        embedding_models=CoreEmbeddingModels(),
    )
    # Each registers itself on import.
    from specivo.services import (  # noqa: F401
        chat_links,
        chat_request_notifications,
        meeting_conversation,
        meeting_outcome_hooks,
        meeting_series_memory,
        meeting_transcript_expiry,
        passage_link_hooks,
        request_suggestion_run,
    )
    from specivo.services.speech import meeting_hooks  # noqa: F401

    conversations.mark_core_loaded()


install()
