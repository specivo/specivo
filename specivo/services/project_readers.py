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

from sqlalchemy import and_, or_, select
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
    enabled = await session.scalar(
        select(EnabledModule.id).where(EnabledModule.project_id == project_id, EnabledModule.name == module)
    )
    if enabled is None:
        return set(), set()
    active = and_(User.status == "active", User.is_anonymous.is_(False))
    # Administrators by the rule for stored accounts: an administrator agent whose person is not
    # an active administrator is judged by its own roles.
    holds_admin = acting_principal.account_holds_admin_clause()
    admins = set((await session.execute(select(User.id).where(holds_admin, active))).scalars())
    direct = (
        select(Member.user_id.label("user_id"), Role.permissions)
        .join(MemberRole, MemberRole.member_id == Member.id)
        .join(Role, Role.id == MemberRole.role_id)
        .where(Member.project_id == project_id, Member.user_id.is_not(None))
    )
    via_group = (
        select(UserGroupMember.user_id.label("user_id"), Role.permissions)
        .join(Member, Member.group_id == UserGroupMember.group_id)
        .join(MemberRole, MemberRole.member_id == Member.id)
        .join(Role, Role.id == MemberRole.role_id)
        .where(Member.project_id == project_id)
    )
    granted: set[int] = set()
    for stmt in (direct, via_group):
        for user_id, permissions in await session.execute(stmt):
            if role_grants(permissions or (), permission):
                granted.add(int(user_id))
    if granted:
        granted = set((await session.execute(select(User.id).where(id_in(User.id, sorted(granted)), active))).scalars())
    return admins, granted
