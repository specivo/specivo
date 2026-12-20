"""An API key may not grant rights to its own account, nor to agents its person runs.

A key, whoever it belongs to, cannot put a *protected account* into a user
group, give a protected account a project membership, change the roles a
protected account's membership holds, directly or through a user group a
protected account is in, change the permissions or visibility of a role a
protected account holds (the Non member role included, which every signed-in
account holds on a public project), or change that role's workflow in a way
that can widen it (add a status transition; add or delete a field rule, since
a ``required`` rule outranks another role's ``readonly``).

The protected accounts of a key's account are:

- the account itself;
- the person the account works for (a service account's ``works_for_id``)
  and every service account working for the same person; for a person's
  key, that person's agents (a person's key may be the key of an agent);
- every administrator service account.

These changes need the person signed in (or another administrator). An agent
with a key could otherwise grant itself rights that outlive the person it
works for: an administrator agent keeps project roles and group memberships
after its person stops being an administrator, while its admin rights are held
back (``acting_principal.admin_held_back``). Two agents of one person (key A
adds agent B to a project as Manager, or adds a group A is not in and lets B
put A into it) would get the same through each other.

Changes that name another account, a service account of another person
included (agent provisioning), or that take access away (leaving a group,
removing a membership, deleting a transition that is not the last one), stay
key-accessible, so automation keeps working. To
give up roles of its own membership, a key removes the membership. The
refusal is 403 ``api_key_not_allowed``, like the session-only admin routes
(``specivo.api.v1.admin.require_admin_session_api``); the REST request audit
records it as an ``api_request`` row with status 403.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError
from specivo.models.member import Member, MemberRole
from specivo.models.role import Role, RoleBuiltin
from specivo.models.user import User
from specivo.models.user_group import UserGroupMember

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement, Select

CODE = "api_key_not_allowed"

#: Role fields that decide what its holders may do or see; ``name`` and ``assignable`` do not.
RIGHTS_FIELDS = frozenset({"permissions", "users_visibility", "time_entries_visibility", "ai_usage_visibility"})


def _refusal() -> AppError:
    return AppError(
        code=CODE,
        message=(
            "An API key cannot grant rights to its own account or to the agents of its person; "
            "sign in to make this change"
        ),
        status_code=403,
    )


def _protected(caller: User) -> ColumnElement[bool]:
    """The ``users`` rows a key of *caller* may not grant rights to (see the module docstring)."""
    person_id = caller.works_for_id if caller.is_service_account else caller.id
    rules = [User.id == caller.id, and_(User.is_service_account.is_(True), User.is_admin.is_(True))]
    if person_id is not None:
        # The person too: what an agent grants its person, an agent holding the person's own key gets.
        rules.append(or_(User.id == person_id, and_(User.is_service_account.is_(True), User.works_for_id == person_id)))
    return or_(*rules)


def _protected_ids(caller: User) -> Select[int]:
    return select(User.id).where(_protected(caller))


def _groups_with_protected(caller: User) -> Select[int]:
    return select(UserGroupMember.group_id).where(UserGroupMember.user_id.in_(_protected_ids(caller)))


async def _exists(db: AsyncSession, stmt: Select[int]) -> bool:
    return (await db.scalar(stmt.limit(1))) is not None


async def refuse_key_granting_self(
    db: AsyncSession,
    *,
    api_key_id: int | None,
    caller: User,
    user_id: int | None = None,
    group_id: int | None = None,
) -> None:
    """Raise 403 ``api_key_not_allowed`` when a key grants rights to a protected account of *caller*.

    *api_key_id* is ``request.state.api_key_id`` (``None`` for a session).
    The grant names *user_id* (refused when it is a protected account) or
    *group_id* (refused when a protected account is in that group).
    """
    if api_key_id is None:
        return
    if user_id is not None and await _exists(db, _protected_ids(caller).where(User.id == user_id)):
        raise _refusal()
    if group_id is not None and await _exists(
        db, _groups_with_protected(caller).where(UserGroupMember.group_id == group_id)
    ):
        raise _refusal()


async def _protected_hold_role(db: AsyncSession, caller: User, role_id: int) -> bool:
    """Whether a protected account of *caller* holds *role_id*: the Non member role, or in a membership
    of its own or of a group it is in."""
    if await db.scalar(select(Role.builtin).where(Role.id == role_id)) == RoleBuiltin.NON_MEMBER:
        return True
    stmt = (
        select(MemberRole.id)
        .join(Member, Member.id == MemberRole.member_id)
        .where(
            MemberRole.role_id == role_id,
            or_(Member.user_id.in_(_protected_ids(caller)), Member.group_id.in_(_groups_with_protected(caller))),
        )
    )
    return await _exists(db, stmt)


async def refuse_key_editing_held_role(
    db: AsyncSession,
    *,
    api_key_id: int | None,
    caller: User,
    role_id: int,
    fields: Collection[str],
) -> None:
    """Raise 403 ``api_key_not_allowed`` when a key changes the rights of a role a protected account holds.

    *fields* are the fields the request sets; only :data:`RIGHTS_FIELDS` count.
    """
    if api_key_id is None or not RIGHTS_FIELDS.intersection(fields):
        return
    if await _protected_hold_role(db, caller, role_id):
        raise _refusal()


async def refuse_key_widening_role_workflow(
    db: AsyncSession,
    *,
    api_key_id: int | None,
    caller: User,
    role_id: int,
) -> None:
    """Raise 403 ``api_key_not_allowed`` when a key widens the workflow of a role a protected account holds.

    The caller calls this for a change that can widen what the role's holders
    may do: a new status transition, and any field rule written or deleted
    (deleting lifts a rule; a ``required`` rule outranks the ``readonly`` of
    another role the account holds, see ``WorkflowService.get_field_rules``).
    Deleting transitions stays key-accessible, except the last one of the
    instance (``key_access_widening``: an empty table allows every transition).
    """
    if api_key_id is None:
        return
    if await _protected_hold_role(db, caller, role_id):
        raise _refusal()
