"""Who reads a module's content in which project, by a view permission: shared by meetings and conversations.

- :func:`granting_project_ids`: the projects in which one reader holds the
  permission with its module on (the read side);
- :func:`audience`: the stored accounts that hold it in one project, whatever
  API key or principal is current (the recipients of live events, never a
  read check).

Both leave out what depends on the single item: a restricted meeting's
participants, a conversation's members.
"""

from __future__ import annotations

from sqlalchemy import and_, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.sql_ids import id_in
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.models.user_group import UserGroupMember
from specivo.services import acting_principal
from specivo.services.permission_service import Permission, projects_granting, role_grants, user_memberships


async def granting_project_ids(session: AsyncSession, user: User, permission: Permission) -> set[int]:
    """The projects in which *user* holds *permission* with its module on, within the key's limit.

    Not for administrators, whose reach is the module and the key limit alone.
    """
    if user.is_anonymous:
        return set()
    member_ids = set(await user_memberships(session, user))
    candidates = select(Project).where(or_(id_in(Project.id, member_ids), Project.is_public.is_(True)))
    projects = list((await session.execute(candidates)).scalars())
    return await projects_granting(session, user, projects, permission, module=True)


async def audience(
    session: AsyncSession, project_id: int, module: str, permission: Permission
) -> tuple[set[int], set[int]]:
    """``(administrators, holders of permission)`` among active accounts; nobody when *module* is off.

    Administrators by the rule for stored accounts
    (``acting_principal.account_holds_admin_clause``); holders are the members
    whose roles, held directly or through a group, grant *permission*.
    """
    admins, holders = await audiences(session, {project_id}, module, permission)
    return (admins, holders[project_id]) if project_id in holders else (set(), set())


async def audiences(
    session: AsyncSession, project_ids: set[int], module: str, permission: Permission
) -> tuple[set[int], dict[int, set[int]]]:
    """Shared administrators and per-project permission holders, for enabled projects only."""
    if not project_ids:
        return set(), {}
    enabled = set(
        await session.scalars(
            select(EnabledModule.project_id).where(
                id_in(EnabledModule.project_id, project_ids), EnabledModule.name == module
            )
        )
    )
    if not enabled:
        return set(), {}
    active = and_(User.status == "active", User.is_anonymous.is_(False))
    holds_admin = acting_principal.account_holds_admin_clause()
    admins = set(await session.scalars(select(User.id).where(holds_admin, active)))
    direct = (
        select(Member.project_id, Member.user_id.label("user_id"), Role.permissions)
        .join(MemberRole, MemberRole.member_id == Member.id)
        .join(Role, Role.id == MemberRole.role_id)
        .where(id_in(Member.project_id, enabled), Member.user_id.is_not(None))
    )
    via_group = (
        select(Member.project_id, UserGroupMember.user_id.label("user_id"), Role.permissions)
        .join(Member, Member.group_id == UserGroupMember.group_id)
        .join(MemberRole, MemberRole.member_id == Member.id)
        .join(Role, Role.id == MemberRole.role_id)
        .where(id_in(Member.project_id, enabled))
    )
    grants = union_all(direct, via_group).subquery()
    rows = await session.execute(
        select(grants.c.project_id, grants.c.user_id, grants.c.permissions)
        .join(User, User.id == grants.c.user_id)
        .where(active)
    )
    holders: dict[int, set[int]] = {project_id: set() for project_id in enabled}
    for project_id, user_id, permissions in rows:
        if role_grants(permissions or (), permission):
            holders[project_id].add(user_id)
    return admins, holders
