"""``$git``'s membership in a project: one role per repository switch that needs it.

Merge automation and issue mirroring both run as ``$git`` with a real
project role:

- while any integration of the project has **merge automation** on, ``$git``
  holds the merge role: the one the manager picked, else the one it holds,
  else the Automation role;
- while any integration **mirrors issues**, it holds the Issue mirror role
  (``system_key = 'issue_mirror'``: ``view_issues``, ``add_issues``, own
  issues only).

Each role goes when its switch goes off on the project's last integration
that had it; the membership goes with the last role. Every membership change
writes the audit row the members API writes, with whoever changed the setting
as the actor.
"""

from __future__ import annotations

import logging

from fastapi import Request
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import GIT_LOGIN
from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.models.member import Member, MemberRole
from specivo.models.repository import RepositoryIntegration
from specivo.models.role import (
    ROLE_SYSTEM_KEY_AUTOMATION,
    ROLE_SYSTEM_KEY_CONVERSATION_BOT,
    ROLE_SYSTEM_KEY_ISSUE_MIRROR,
    Role,
    RoleBuiltin,
)
from specivo.models.user import User
from specivo.schemas.repository import RepositorySettings

logger = logging.getLogger(__name__)


async def automation_role(session: AsyncSession) -> Role | None:
    """The Automation role ``$git`` gets for merge automation unless a manager picks another.

    Found by its ``system_key``, so an administrator may rename it.
    """
    return await _system_role(session, ROLE_SYSTEM_KEY_AUTOMATION)


async def issue_mirror_role(session: AsyncSession) -> Role | None:
    """The Issue mirror role ``$git`` holds while a repository of the project mirrors issues."""
    return await _system_role(session, ROLE_SYSTEM_KEY_ISSUE_MIRROR)


async def _system_role(session: AsyncSession, key: str) -> Role | None:
    return (await session.execute(select(Role).where(Role.system_key == key))).scalar_one_or_none()


def _git_roles(project_id: int):
    return (
        select(MemberRole.role_id, Role.system_key)
        .join(Member, Member.id == MemberRole.member_id)
        .join(User, User.id == Member.user_id)
        .join(Role, Role.id == MemberRole.role_id)
        .where(User.login == GIT_LOGIN, Member.project_id == project_id)
    )


async def mirror_role_ids(session: AsyncSession, project_id: int) -> list[int]:
    """The roles ``$git`` changes mirrored issues of the project with: its own there, and the Issue mirror role.

    That role is counted before mirroring is switched on, too: ``$git`` gets it then.
    """
    held = set(await session.scalars(_git_roles(project_id).with_only_columns(MemberRole.role_id)))
    role = await issue_mirror_role(session)
    return sorted(held | ({role.id} if role is not None else set()))


async def git_role_id(session: AsyncSession, project_id: int) -> int | None:
    """The project role ``$git`` holds, shown as ``automation_role_id``: the merge role first, else Issue mirror."""
    mirror_last = case((Role.system_key == ROLE_SYSTEM_KEY_ISSUE_MIRROR, 1), else_=0)
    stmt = _git_roles(project_id).order_by(mirror_last, MemberRole.id).limit(1)
    row = (await session.execute(stmt)).first()
    return int(row.role_id) if row is not None else None


async def _merge_role_held(session: AsyncSession, project_id: int) -> int | None:
    stmt = (
        _git_roles(project_id)
        .where((Role.system_key.is_(None)) | (Role.system_key != ROLE_SYSTEM_KEY_ISSUE_MIRROR))
        .order_by(MemberRole.id)
        .limit(1)
    )
    row = (await session.execute(stmt)).first()
    return int(row.role_id) if row is not None else None


def _switches(integrations: list[RepositoryIntegration]) -> tuple[bool, bool]:
    """Whether any integration has merge automation on, and whether any mirrors issues."""
    from specivo.services.issue_mirror.settings import supports_mirroring

    merge = mirror = False
    for integration in integrations:
        settings = RepositorySettings.model_validate(integration.settings or {}, strict=False)
        merge = merge or settings.merge_automation_enabled
        block = settings.issue_mirror
        mirror = mirror or (block is not None and block.enabled and supports_mirroring(integration.provider))
    return merge, mirror


async def merge_roles(session: AsyncSession) -> list[Role]:
    """The roles ``$git`` may be given for merge automation, in order.

    Every ordinary role, the unassignable Automation role included (it is
    the default), but not Issue mirror or Conversation bot.
    """
    rows = await session.scalars(
        select(Role)
        .where(
            Role.builtin == RoleBuiltin.CUSTOM,
            func.coalesce(Role.system_key, "").not_in((ROLE_SYSTEM_KEY_ISSUE_MIRROR, ROLE_SYSTEM_KEY_CONVERSATION_BOT)),
        )
        .order_by(Role.position, Role.id)
    )
    return list(rows)


async def merge_role(session: AsyncSession, project_id: int, role_id: int | None) -> Role:
    """The merge role ``$git`` should hold: *role_id*, else the one it holds, else Automation."""
    if role_id is None:
        role_id = await _merge_role_held(session, project_id)
    if role_id is None:
        role = await automation_role(session)
        if role is None:
            raise ValidationError("Pick a project role for merge automation", field="automation_role_id")
        return role
    role = await session.get(Role, role_id)
    if role is None:
        raise NotFoundError(f"Role {role_id} not found")
    if role.builtin != RoleBuiltin.CUSTOM:
        raise ValidationError("Builtin roles cannot be given to a membership", field="automation_role_id")
    if role.system_key == ROLE_SYSTEM_KEY_CONVERSATION_BOT:
        raise ValidationError(
            "The Conversation bot role cannot be the merge automation role", field="automation_role_id"
        )
    if role.system_key == ROLE_SYSTEM_KEY_ISSUE_MIRROR:
        raise ValidationError("The Issue mirror role cannot be the merge automation role", field="automation_role_id")
    return role


async def _audit(
    session: AsyncSession,
    action: str,
    project_id: int,
    git: User,
    actor: User,
    roles: list[str] | None,
    request: Request | None,
) -> None:
    """The members API's audit row; like there, a failed audit never fails the change it describes.

    The savepoint keeps a failed insert from breaking the settings change's transaction.
    """
    from specivo.services.security_audit_service import MemberAction, SecurityAuditService

    try:
        async with session.begin_nested():
            await SecurityAuditService().log_member_change(
                session=session,
                action=MemberAction(action),
                user_id=actor.id,
                project_id=project_id,
                target_user_id=git.id,
                target_login=git.login,
                roles=roles,
                request=request,
            )
    except Exception:
        logger.warning("Audit of the $git membership in project %d failed", project_id, exc_info=True)


async def _wanted_roles(session: AsyncSession, project_id: int, role_id: int | None) -> list[Role]:
    from specivo.services.repository_service import RepositoryIntegrationService

    merge, mirror = _switches(await RepositoryIntegrationService().list_for_project(session, project_id))
    roles: list[Role] = []
    if merge:
        roles.append(await merge_role(session, project_id, role_id))
    if mirror:
        role = await issue_mirror_role(session)
        if role is None:
            raise ValidationError("The Issue mirror role is missing; run the database migrations", field="settings")
        roles.append(role)
    return roles


async def sync(
    session: AsyncSession, project_id: int, role_id: int | None, *, actor: User, request: Request | None = None
) -> User:
    """Give ``$git`` exactly the roles the project's switches need (module docstring); returns ``$git``."""
    from specivo.services.repository_hooks import get_git_user

    git = await get_git_user(session)
    roles = await _wanted_roles(session, project_id, role_id)
    member = (
        await session.execute(select(Member).where(Member.user_id == git.id, Member.project_id == project_id))
    ).scalar_one_or_none()
    if not roles:
        if member is not None:
            await session.delete(member)
            await session.flush()
            await _audit(session, "removed", project_id, git, actor, None, request)
            logger.info("Merge automation and issue mirroring off in project %d: $git membership removed", project_id)
        return git
    action = "roles_changed"
    if member is None:
        member = Member(user_id=git.id, project_id=project_id)
        session.add(member)
        await session.flush()
        action = "added"
    current = list((await session.execute(select(MemberRole).where(MemberRole.member_id == member.id))).scalars())
    if sorted(mr.role_id for mr in current) == sorted(role.id for role in roles):
        return git
    for member_role in current:
        await session.delete(member_role)
    await session.flush()
    session.add_all([MemberRole(member_id=member.id, role_id=role.id) for role in roles])
    await session.flush()
    from specivo.services.permission_service import clear_role_cache

    clear_role_cache(session)
    await _audit(session, action, project_id, git, actor, [role.name for role in roles], request)
    logger.info("Project %d: $git holds roles %s", project_id, [role.id for role in roles])
    return git
