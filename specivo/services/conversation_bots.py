"""The service account of a chat source: made with the source, given its role in projects, and its API key.

A bot sends messages and reads nothing. Its account holds the role
"Conversation bot" (``ingest_conversations`` and nothing else) in the projects
an administrator picks, and its key is limited to them. The key is returned
once, by :func:`create_with_account` and :func:`mint_key`.

An administrator does this signed in, never through an API key: a key that
makes keys would outlive its own end. The source itself is the conversations
package's (``conversations.api.SourceService``).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import exists, or_, select

from specivo.conversations import api as conversations
from specivo.conversations.schemas.source import SourceCreate, SourceKind, SourceName, SourceSettings
from specivo.core.account_status import may_use_api_key
from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.sql_ids import id_in
from specivo.core.sql_like import containing
from specivo.core.utils import utcnow
from specivo.models.project import EnabledModule, Project
from specivo.models.role import ROLE_SYSTEM_KEY_CONVERSATION_BOT, Role
from specivo.models.user import User
from specivo.services import account_admin, conversation_partitions
from specivo.services.api_key_service import ApiKeyService
from specivo.services.audit_best_effort import best_effort_audit
from specivo.services.browser_session import require_browser_session
from specivo.services.conversation_ports import bot_accounts
from specivo.services.permission_service import (
    Permission,
    ResolvedRole,
    get_user_roles,
    projects_granting,
    user_memberships,
)
from specivo.services.project_service import Principal, ProjectService
from specivo.services.security_audit_service import MemberAction, SecurityAuditService

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

#: Projects one bot is given at a time.
MAX_PROJECTS = 50
#: A bot receives no mail: its account gets an address nothing can be sent to.
_NO_MAIL = "service-account.invalid"

_accounts = ApiKeyService()
_projects = ProjectService()
_sources = conversations.SourceService()
_audit = SecurityAuditService()

ProjectKeys = Annotated[list[Annotated[str, Field(min_length=1, max_length=128)]], Field(max_length=MAX_PROJECTS)]


class BotSourceCreate(BaseModel):
    """A source together with the account that sends for it."""

    model_config = ConfigDict(extra="forbid")

    kind: SourceKind
    name: SourceName
    settings: SourceSettings = Field(default_factory=SourceSettings)
    login: str = Field(min_length=3, max_length=100, pattern=r"^[a-z0-9_-]+$")
    projects: ProjectKeys = Field(min_length=1)


@dataclass(frozen=True, slots=True)
class NewKey:
    """A key to show once, with whom and what it is for."""

    source_id: int
    source_name: str
    login: str
    raw_key: str = field(repr=False)
    projects: list[Project]
    #: Whether sending messages is all the account may do in the projects.
    only_sends: bool


@dataclass(frozen=True, slots=True)
class BotAccount:
    """The account a source has, in whatever state it is."""

    account: User
    #: Whether its API keys work: a lock stops passwords only (``core.account_status``).
    keys_work: bool
    #: Whether the source can get another key for it: it is active, and no administrator.
    takes_keys: bool
    #: Whether it may do more than send messages, in any project.
    does_more: bool
    sends_to: list[Project]


def _takes_chats() -> ColumnElement[bool]:
    """Projects with the conversations module on."""
    return exists().where(EnabledModule.project_id == Project.id, EnabledModule.name == conversations.MODULE)


async def projects_to_pick(session: AsyncSession, q: str, offset: int, limit: int) -> list[Project]:
    """Projects a bot can be given, by name: those that take chats. For administrators."""
    pattern = containing(q)
    rows = await session.scalars(
        select(Project)
        .where(
            Project.deleting_at.is_(None),
            _takes_chats(),
            or_(Project.key.ilike(pattern, escape="\\"), Project.name.ilike(pattern, escape="\\")),
        )
        .order_by(Project.name, Project.id)
        .offset(offset)
        .limit(limit)
    )
    return list(rows)


async def accounts_to_pick(session: AsyncSession, q: str, offset: int, limit: int) -> list[User]:
    """Accounts a source can be given, by name: active service accounts, no administrators. For administrators."""
    pattern = containing(q)
    rows = await session.scalars(
        select(User)
        .where(
            *bot_accounts(),
            or_(User.login.ilike(pattern, escape="\\"), User.display_name.ilike(pattern, escape="\\")),
        )
        .order_by(User.login)
        .offset(offset)
        .limit(limit)
    )
    return list(rows)


async def active_account(session: AsyncSession, user_id: int | None) -> User | None:
    """The service account with this id, while a source can be given it. For administrators."""
    if user_id is None:
        return None
    account: User | None = await session.scalar(
        select(User).where(User.id == user_id, *bot_accounts()).execution_options(populate_existing=True)
    )
    return account


async def accounts_by_ids(session: AsyncSession, ids: Iterable[int | None]) -> dict[int, User]:
    """The accounts with these ids, whatever their state. For administrators."""
    wanted = {uid for uid in ids if uid is not None}
    return {account.id: account for account in await session.scalars(select(User).where(id_in(User.id, wanted)))}


async def account_of(session: AsyncSession, user_id: int | None) -> BotAccount | None:
    """What the account of a source can do now; None when there is none any more. For administrators."""
    account = (await accounts_by_ids(session, [user_id])).get(user_id or 0)
    if account is None:
        return None
    keys_work = may_use_api_key(account)
    held = await user_memberships(session, account)
    return BotAccount(
        account=account,
        keys_work=keys_work,
        takes_keys=await active_account(session, user_id) is not None,
        does_more=account.is_admin or _more_than_sending(role for roles in held.values() for role in roles),
        sends_to=await sends_to(session, account) if keys_work else [],
    )


async def project_names(session: AsyncSession, keys: Collection[str]) -> dict[str, str]:
    """The names of the projects with these keys. For administrators."""
    rows = await session.execute(select(Project.key, Project.name).where(Project.key.in_(sorted(keys))))
    return dict(rows.tuples().all())


async def sends_to(session: AsyncSession, account: User) -> list[Project]:
    """The projects *account* may send messages to now, by key."""
    projects = list(
        await session.scalars(
            select(Project).where(Project.deleting_at.is_(None), _takes_chats()).order_by(Project.key)
        )
    )
    granted = await projects_granting(session, account, projects, Permission.INGEST_CONVERSATIONS, module=True)
    return [project for project in projects if project.id in granted]


def _more_than_sending(roles: Iterable[ResolvedRole]) -> bool:
    return not {permission for role in roles for permission in role.permissions} <= {Permission.INGEST_CONVERSATIONS}


async def _only_sends(session: AsyncSession, account: User, projects: Collection[Project]) -> bool:
    """Whether *account* holds nothing but ``ingest_conversations`` in *projects*."""
    if account.is_admin:
        return False
    roles = [role for project in projects for role in await get_user_roles(session, account, project)]
    return not _more_than_sending(roles)


async def named_projects(session: AsyncSession, keys: Sequence[str]) -> list[Project]:
    """The projects *keys* name, each once; 422 on ``projects`` for an unknown one or one that takes no chats."""
    if len(keys) > MAX_PROJECTS:
        raise ValidationError(_("Choose at most %(count)s projects") % {"count": MAX_PROJECTS}, field="projects")
    found: dict[int, Project] = {}
    for key in keys:
        try:
            project = await _projects.get_by_key(session, key.strip().upper())
        except NotFoundError:
            raise ValidationError(_("Unknown project: %(key)s") % {"key": key}, field="projects") from None
        found[project.id] = project
    open_ids = set(
        await session.scalars(
            select(EnabledModule.project_id).where(
                EnabledModule.project_id.in_(sorted(found)), EnabledModule.name == conversations.MODULE
            )
        )
    )
    for project in found.values():
        if project.id not in open_ids:
            raise ValidationError(
                _("Turn on the Conversations module in %(key)s first") % {"key": project.key}, field="projects"
            )
    return list(found.values())


async def create_with_account(
    session: AsyncSession, data: BotSourceCreate, admin: User, request: Request | None = None
) -> NewKey:
    """Make the account, give it its role in the projects, make the source and the key; all or nothing."""
    require_browser_session(admin.id, in_request=False)
    projects = await named_projects(session, data.projects)
    account = User(
        login=data.login,
        email=f"{data.login}@{_NO_MAIL}",
        display_name=data.name,
        status="active",
        is_service_account=True,
        email_verified_at=utcnow(),
    )
    await account_admin.add_account(session, account, admin, request)
    source = await create_for_account(
        session,
        SourceCreate(kind=data.kind, name=data.name, service_account_id=account.id, settings=data.settings),
        admin,
    )
    return await _give_key(session, source, account, projects, admin, request)


async def create_for_account(session: AsyncSession, data: SourceCreate, admin: User) -> conversations.ChatSource:
    """A source for an account there is already; its roles and keys stay as they are."""
    source = await _sources.create(session, data, admin)
    conversation_partitions.ensure_soon(session)  # the first source puts chats in use
    return source


async def mint_key(
    session: AsyncSession, source_id: int, keys: Sequence[str], admin: User, request: Request | None = None
) -> NewKey:
    """Another key for the source's account, which may also send to the projects *keys* from now on.

    It is limited to every project the account may send to. The keys it has keep working until somebody ends them.
    *admin* is asked again once the source is locked.
    """
    require_browser_session(admin.id, in_request=False)
    source = await _sources.lock_with_account(session, source_id, admin)
    account = await active_account(session, source.service_account_id)
    if account is None:
        raise ValidationError(_("The source has no account that can get a key. Choose one first."), field="projects")
    added = await named_projects(session, keys)
    return await _give_key(session, source, account, added, admin, request)


async def _give_key(
    session: AsyncSession,
    source: conversations.ChatSource,
    account: User,
    added: Collection[Project],
    admin: User,
    request: Request | None,
) -> NewKey:
    before = {project.id for project in await sends_to(session, account)}
    await _give_role(session, account, [p for p in added if p.id not in before], admin, request)
    projects = await sends_to(session, account)
    if not projects:
        raise ValidationError(_("Choose at least one project the bot sends to"), field="projects")
    key, raw_key = await _accounts.create_key(
        session,
        account.id,
        source.name,
        scopes={"projects": [project.id for project in projects]},
        check_scope_access=False,
    )
    await account_admin.audit_account_change(
        session, request, admin, "api_key_created", account, key_name=key.name, conversation_source_id=source.id
    )
    return NewKey(
        source.id, source.name, account.login, raw_key, projects, await _only_sends(session, account, projects)
    )


async def _give_role(
    session: AsyncSession, account: User, projects: Collection[Project], admin: User, request: Request | None
) -> None:
    """The role "Conversation bot" in each of *projects*, audited as any other membership."""
    if not projects:
        return
    role = (
        await session.scalars(select(Role).where(Role.system_key == ROLE_SYSTEM_KEY_CONVERSATION_BOT))
    ).one()  # made by a migration, and never deleted
    for project in projects:
        await _projects.add_member(session, project, Principal.user(account.id), [role.id])
        async with best_effort_audit(session, "member_change", user_id=admin.id, project_id=project.id):
            await _audit.log_member_change(
                session,
                MemberAction.ADDED,
                admin.id,
                project.id,
                target_user_id=account.id,
                target_login=account.login,
                roles=[role.name],
                request=request,
            )
