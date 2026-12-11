"""Which users a reader may list: the one cross-project user rule.

Every listing of users a non-admin can reach (user autocomplete, watcher
lists, the names on issue history, activity and notifications, meeting
participants) goes through :func:`visible_users_clause`. It reads the same
membership roles as ``permission_service``.

An agent working for a person lists only the users both it and that person
may list (``acting_principal.read_binding``): it never names to its person a
user the person could not list. A missing or inactive person leaves the
agent only itself.
"""

from __future__ import annotations

from sqlalchemy import and_, exists, or_, select, union
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.models.member import Member
from specivo.models.project import Project
from specivo.models.role import USERS_VISIBILITY_ALL
from specivo.models.user import User
from specivo.models.user_group import UserGroupMember
from specivo.services import acting_principal
from specivo.services.api_key_scope import acts_as_admin, is_limited_key


async def sees_all_users(session: AsyncSession, user: User) -> bool:
    """Return whether *user*'s own roles let them list every user rather than the members of reachable projects.

    Follows Redmine: when the user's memberships (their own and their groups')
    carry roles, any of those roles with ``users_visibility = 'all'`` is
    enough; a user without any membership role falls back to the Non member
    role. The anonymous user never sees all users. Admins always do. A
    project-limited API key never does: it sees the members of its projects.
    An agent's person is not considered here (:func:`visible_users_clause` adds it).
    """
    from specivo.services.permission_service import _memberships, get_non_member_role

    if is_limited_key():
        return False
    if acts_as_admin(user):
        return True
    if user.is_anonymous:
        return False

    visibilities = {role.users_visibility for roles in (await _memberships(session, user)).values() for role in roles}
    if visibilities:
        return USERS_VISIBILITY_ALL in visibilities

    non_member = await get_non_member_role(session)
    # No Non member row means an unmigrated database; keep the permissive default.
    return non_member is None or non_member.users_visibility == USERS_VISIBILITY_ALL


async def visible_users_clause(session: AsyncSession, viewer: User) -> ColumnElement[bool] | None:
    """Return a predicate over ``users`` selecting the users *viewer* may list, or None for no limit.

    The one definition behind every user listing a non-admin can reach (user
    autocomplete, watcher lists, names in history and notifications). For an
    agent working for a person, the users both may list, plus the agent
    itself; see the module docstring.

    It only narrows: callers keep their own filters (active users,
    ``real_users_clause``).
    """
    own = await _own_users_clause(session, viewer)
    binding = await acting_principal.read_binding(session, viewer)
    if binding is None:
        return own
    if binding.person is None:
        return User.id == viewer.id
    person = await _own_users_clause(session, binding.person)
    if person is None:
        return own
    return or_(User.id == viewer.id, person if own is None else and_(own, person))


async def _own_users_clause(session: AsyncSession, viewer: User) -> ColumnElement[bool] | None:
    """*viewer*'s own rule: None when :func:`sees_all_users`, else themselves and the members of reachable projects.

    A member holds a membership, directly or through a user group, on a
    project the viewer can reach (``ProjectService.accessible_projects_clause``).
    """
    if await sees_all_users(session, viewer):
        return None

    from specivo.services.project_service import ProjectService

    accessible = await ProjectService().accessible_projects_clause(session, viewer)
    reachable = select(Project.id)
    if accessible is not None:
        reachable = reachable.where(accessible)

    direct = select(Member.user_id.label("user_id")).where(
        Member.user_id.is_not(None), Member.project_id.in_(reachable)
    )
    via_group = (
        select(UserGroupMember.user_id.label("user_id"))
        .join(Member, Member.group_id == UserGroupMember.group_id)
        .where(Member.project_id.in_(reachable))
    )
    member_ids = union(direct, via_group).subquery()
    is_member = exists(select(member_ids.c.user_id).where(member_ids.c.user_id == User.id))
    return or_(User.id == viewer.id, is_member)
