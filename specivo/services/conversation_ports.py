"""Core's side of the conversations boundary: the ports, implemented and registered, and the hooks core fills in.

:mod:`specivo.conversations` asks core everything through four ports
(:mod:`specivo.conversations.ports`); this module answers them from core's
services and models and registers them with :func:`install`, which runs on
import. The web app imports it at start-up; any other entry point (a worker,
a script, a test) gets it on the first port call, because the conversations
package loads this module when nothing is registered yet.

Importing it also registers what core plugs into conversations: the meeting
policy (:mod:`specivo.services.meeting_conversation`) and the passage link
hooks (:mod:`specivo.services.passage_link_hooks`).

- :class:`CoreProjectAccess`: the acting principal, the viewers of a write
  (the actor and the person an agent acts for), the projects a user may open
  conversations of a kind in (``view_meetings`` with the module on for
  meetings, within the API key's project limit, and, for an agent acting
  for a person, the projects both may open), module state, one permission.
- :class:`CorePeople`: display names as a reader may list them (who did
  something in a project only to readers inside it), the
  candidates of speaker matching, and the external participant directory.
- :class:`CoreTargets`: issue and wiki page visibility and edit rights.
- :class:`CoreProjectFacts`: key and search language of projects (no per-project
  time zone or working hours exist yet: ``None``, the instance default).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.conversations import api as conversations
from specivo.core.exceptions import NotFoundError
from specivo.models.agent_session import AgentSession
from specivo.models.auth import ApiKey
from specivo.models.meeting import MODULE_MEETINGS, ExternalParticipant
from specivo.models.member import Member
from specivo.models.project import EnabledModule, Project
from specivo.models.user import User
from specivo.models.user_group import UserGroupMember
from specivo.schemas.meeting import ExternalParticipantOut, ParticipantUserOut
from specivo.services import acting_principal, meeting_participants, nameable_users
from specivo.services.anonymous_user_service import real_users_clause
from specivo.services.api_key_scope import acts_as_admin, current_project_scope, is_global_admin
from specivo.services.entity_link_types import ISSUE
from specivo.services.external_participant_service import (
    ExternalParticipantService,
    key_share_locked,
    lock_guest_changes,
    visible_clause,
)
from specivo.services.meeting_link_service import target_project, visible_items
from specivo.services.meeting_visibility import meeting_project_ids
from specivo.services.permission_service import Permission, check_module_permission, check_permission, is_module_enabled
from specivo.services.user_listing import visible_users_clause

#: The module of each kind of conversation.
_MODULES: dict[str, str] = {conversations.KIND_MEETING: MODULE_MEETINGS}

_externals = ExternalParticipantService()
#: The core rows conversations name by id (``conversations.api.REF_*``), by their key column.
_REFERENCED: dict[str, Any] = {
    conversations.REF_USER: User.id,
    conversations.REF_API_KEY: ApiKey.id,
    conversations.REF_AGENT_SESSION: AgentSession.id,
    conversations.REF_EXTERNAL_PARTICIPANT: ExternalParticipant.id,
}


def _module_of(kind: str) -> str:
    module = _MODULES.get(kind)
    if module is None:
        raise KeyError(f"no module for conversations of kind {kind!r}")
    return module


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

    async def granted_project_ids(self, session: AsyncSession, actor: User, kind: str) -> set[int]:
        module = _module_of(kind)
        granted = await self._granted(session, actor, module)
        principal = acting_principal.principal_for(actor.id)
        if granted and principal is not None and principal.acts_for_someone_else:
            person = await session.get(User, principal.on_behalf_of_id, populate_existing=True)
            if person is None or person.status != "active" or person.is_system_principal:
                return set()
            granted &= await self._granted(session, person, module)
        return granted

    async def _granted(self, session: AsyncSession, user: User, module: str) -> set[int]:
        """The projects with *module* on where *user* may open its conversations, within the key's limit."""
        if module != MODULE_MEETINGS:  # pragma: no cover - meetings are the only kind with a module yet
            raise KeyError(module)
        if acts_as_admin(user):
            granted = set(await session.scalars(select(EnabledModule.project_id).where(EnabledModule.name == module)))
        else:
            granted = await meeting_project_ids(session, user)
        scope = current_project_scope()
        return granted if scope is None else granted & set(scope.project_ids)

    async def module_enabled(self, session: AsyncSession, project_id: int, kind: str) -> bool:
        return await is_module_enabled(session, project_id, _module_of(kind))

    async def has_permission(self, session: AsyncSession, actor: User, project_id: int, permission: str) -> bool:
        return await check_permission(actor, project_id, permission, session)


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

    async def lock_users(self, session: AsyncSession, user_ids: Iterable[int]) -> set[int]:
        wanted = sorted({int(uid) for uid in user_ids})
        if not wanted:
            return set()
        rows = await session.scalars(
            select(User.id).where(User.id.in_(wanted)).order_by(User.id).with_for_update(key_share=True)
        )
        return set(rows)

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

    async def user_candidates(
        self,
        session: AsyncSession,
        project_id: int,
        viewers: Sequence[User],
        names: set[str],
        on_roster: conversations.RosterClause,
    ) -> list[conversations.Candidate]:
        is_participant = on_roster(User.id)
        direct = exists(select(Member.id).where(Member.project_id == project_id, Member.user_id == User.id))
        via_group = exists(
            select(Member.id)
            .join(UserGroupMember, UserGroupMember.group_id == Member.group_id)
            .where(Member.project_id == project_id, UserGroupMember.user_id == User.id)
        )
        named = or_(_collapsed(User.display_name).in_(names), func.lower(User.login).in_(names))
        where = await _listable(session, viewers, or_(is_participant, direct, via_group), named)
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
    ) -> list[conversations.Candidate]:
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
        rows = await session.execute(key_share_locked(stmt.order_by(ExternalParticipant.id)))
        return [conversations.Candidate(("external", eid), name, None, bool(p)) for eid, name, p in rows.all()]

    async def externals_by_ids(
        self, session: AsyncSession, project_id: int, ids: Sequence[int], actor: User
    ) -> set[int]:
        return set(await _externals.by_ids(session, project_id, ids, actor))

    async def find_or_create_external(
        self, session: AsyncSession, project_id: int, name: str, actor: User, viewers: Sequence[User]
    ) -> int:
        return (await _externals.find_or_create(session, project_id, name, actor, viewers)).id

    async def externals_out(self, session: AsyncSession, ids: Iterable[int]) -> dict[int, ExternalParticipantOut]:
        # One query even for no ids, so a list's query count does not depend on what its rows name.
        wanted = sorted(set(ids))
        rows = await session.scalars(select(ExternalParticipant).where(ExternalParticipant.id.in_(wanted)))
        return {row.id: ExternalParticipantOut.model_validate(row) for row in rows}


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


class CoreProjectFacts:
    """See the module docstring."""

    async def facts(self, session: AsyncSession, project_ids: Iterable[int]) -> dict[int, conversations.ProjectFact]:
        ids = sorted(set(project_ids))
        if not ids:
            return {}
        rows = await session.execute(select(Project.id, Project.key, Project.fts_language).where(Project.id.in_(ids)))
        return {
            pid: conversations.ProjectFact(
                id=pid, key=key, time_zone=None, search_language=language, working_hours=None
            )
            for pid, key, language in rows.all()
        }


def install() -> None:
    """Register core's ports, the meeting policy, link and outcome hooks, series memory, speech jobs (idempotent)."""
    conversations.register_ports(
        access=CoreProjectAccess(), people=CorePeople(), targets=CoreTargets(), facts=CoreProjectFacts()
    )
    # Each registers itself on import.
    from specivo.services import (  # noqa: F401
        meeting_conversation,
        meeting_outcome_hooks,
        meeting_series_memory,
        passage_link_hooks,
    )
    from specivo.services.speech import meeting_hooks  # noqa: F401

    conversations.mark_core_loaded()


install()
