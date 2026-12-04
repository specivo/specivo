"""An API key may not grant rights to its own account.

A key, whoever it belongs to, cannot put its own account into a user group,
give its own account a project membership, change the roles its own
membership holds, directly or through a user group the account is in, or
change the permissions or visibility of a role its account holds (the Non
member role included, which every signed-in account holds on a public
project). These
changes need the person signed in (or another administrator). An agent with a
key could otherwise grant itself rights that outlive the person it works for:
an administrator agent keeps project roles and group memberships after its
person stops being an administrator, while its admin rights are held back
(``acting_principal.admin_held_back``).

Changes that name another account, or that take access away (leaving a group,
removing a membership), stay key-accessible, so automation keeps working. To
give up roles of its own membership, a key removes the membership. The
refusal is 403 ``api_key_not_allowed``, like the session-only admin routes
(``specivo.api.v1.admin.require_admin_session_api``); the REST request audit
records it as an ``api_request`` row with status 403.
"""

from __future__ import annotations

from collections.abc import Collection

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError
from specivo.models.member import Member, MemberRole
from specivo.models.role import Role, RoleBuiltin
from specivo.models.user_group import UserGroupMember

CODE = "api_key_not_allowed"

#: Role fields that decide what its holders may do or see; ``name`` and ``assignable`` do not.
RIGHTS_FIELDS = frozenset({"permissions", "users_visibility", "time_entries_visibility", "ai_usage_visibility"})


def _refusal() -> AppError:
    return AppError(
        code=CODE,
        message="An API key cannot grant rights to its own account; sign in to make this change",
        status_code=403,
    )


async def _in_group(db: AsyncSession, user_id: int, group_id: int) -> bool:
    stmt = select(UserGroupMember.id).where(UserGroupMember.group_id == group_id, UserGroupMember.user_id == user_id)
    return (await db.scalar(stmt.limit(1))) is not None


async def refuse_key_granting_self(
    db: AsyncSession,
    *,
    api_key_id: int | None,
    caller_id: int,
    user_id: int | None = None,
    group_id: int | None = None,
) -> None:
    """Raise 403 ``api_key_not_allowed`` when a key grants rights to its own account.

    *api_key_id* is ``request.state.api_key_id`` (``None`` for a session).
    The grant names *user_id* (the caller itself is refused) or *group_id*
    (refused when the caller is in that group).
    """
    if api_key_id is None:
        return
    if user_id is not None and user_id == caller_id:
        raise _refusal()
    if group_id is not None and await _in_group(db, caller_id, group_id):
        raise _refusal()


async def _holds_role(db: AsyncSession, user_id: int, role_id: int) -> bool:
    """Whether *user_id* holds *role_id*: the Non member role, or in a membership of its own or of a group it is in."""
    if await db.scalar(select(Role.builtin).where(Role.id == role_id)) == RoleBuiltin.NON_MEMBER:
        return True
    groups = select(UserGroupMember.group_id).where(UserGroupMember.user_id == user_id)
    stmt = (
        select(MemberRole.id)
        .join(Member, Member.id == MemberRole.member_id)
        .where(MemberRole.role_id == role_id, or_(Member.user_id == user_id, Member.group_id.in_(groups)))
        .limit(1)
    )
    return (await db.scalar(stmt)) is not None


async def refuse_key_editing_held_role(
    db: AsyncSession,
    *,
    api_key_id: int | None,
    caller_id: int,
    role_id: int,
    fields: Collection[str],
) -> None:
    """Raise 403 ``api_key_not_allowed`` when a key changes the rights of a role its account holds.

    *fields* are the fields the request sets; only :data:`RIGHTS_FIELDS` count.
    """
    if api_key_id is None or not RIGHTS_FIELDS.intersection(fields):
        return
    if await _holds_role(db, caller_id, role_id):
        raise _refusal()
