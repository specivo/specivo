"""Which users a write may name: active real accounts the actor, and the person an agent acts for, may list.

One rule for every write that puts a user into something by id or login (a
meeting participant, an issue's assignee): the user is active, is a real
account (``real_users_clause``) and is one the actor may list
(``visible_users_clause``). When the actor is an agent working for a person,
that person must be able to list the user too, so an agent never names
somebody its person could not.

Reads of who did something in a project (a transcript's history, who asked
the speech service for its transcript) add one condition: names go only to
readers inside the project (:func:`names_members`), a member (directly or
through a group) or an administrator whose rights reach it, and for an agent
the person it acts for as well. Everyone else reads a role.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import ColumnElement, and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.anonymous_user_service import real_users_clause
from specivo.services.api_key_scope import admin_reaches
from specivo.services.permission_service import membership_roles
from specivo.services.user_listing import visible_users_clause


async def viewers(session: AsyncSession, actor: User) -> list[User]:
    """The actor, and the person an agent acts for: both must be able to see what a write names or a read shows.

    For external participants the actor's own check already includes the
    person (``meeting_visibility``, rule 5); the person stays in the list for
    users, whose visibility rule (``visible_users_clause``) knows no person,
    and for a meeting's version (``MeetingService``).
    """
    principal = acting_principal.principal_for(actor.id)
    if principal is None or not principal.acts_for_someone_else:
        return [actor]
    person = await session.get(User, principal.on_behalf_of_id)
    if person is None or person.status != "active":
        # Fail closed: never fall back to the account's own rights (403 ``on_behalf_of_inactive``).
        # Keys of such agents are refused when they authenticate; this holds without that.
        await acting_principal.require_active_person(session, actor, principal)
    if person is None:
        raise AssertionError("unreachable: a missing person is refused above")
    return [actor, person]


async def viewers_users_clause(session: AsyncSession, actor: User) -> ColumnElement[bool] | None:
    """A predicate over ``users``: the users every viewer (:func:`viewers`) may list; None for no limit."""
    clauses = []
    for viewer in await viewers(session, actor):
        clause = await visible_users_clause(session, viewer)
        if clause is not None:
            clauses.append(clause)
    return and_(*clauses) if clauses else None


async def listable_by_viewers(session: AsyncSession, reader: User, user_ids: Iterable[int]) -> dict[int, User]:
    """The users among *user_ids* that *reader*, and the person an agent acts for, may both list.

    The one rule for naming a user on a read (meetings, provenance, decisions):
    one statement with the directory clause (``visible_users_clause``) of each viewer.
    """
    wanted = set(user_ids)
    if not wanted:
        return {}
    stmt = select(User).where(User.id.in_(wanted))
    clause = await viewers_users_clause(session, reader)
    if clause is not None:
        stmt = stmt.where(clause)
    return {u.id: u for u in (await session.execute(stmt)).scalars()}


async def names_members(session: AsyncSession, project_id: int, reader: User, *, allow_public: bool = False) -> bool:
    """Whether *reader* may see who did something in the project by name (see the module docstring).

    Every viewer (:func:`viewers`: the reader, and the person an agent acts
    for) must be a member of the project or an administrator whose rights
    reach it in this call (``admin_reaches``: not through a key limited to
    other projects, not an administrator's agent working for a person who is
    no administrator). An anonymous reader never is. An agent whose person is
    inactive is refused (``viewers`` fails closed). With *allow_public*, a
    public project skips the membership gate and still uses the directory
    rule when resolving names.
    """
    project = await session.get(Project, project_id)
    if project is None:
        return False
    if allow_public and project.is_public:
        return True
    for viewer in await viewers(session, reader):
        if viewer.is_anonymous:
            return False
        if admin_reaches(viewer, project_id):
            continue
        if await membership_roles(session, viewer, project) is None:
            return False
    return True


async def usable_users(session: AsyncSession, actor: User, ids: set[int]) -> set[int]:
    """The ids among *ids* of active real users *actor* may list."""
    if not ids:
        return set()
    stmt = select(User.id).where(User.id.in_(ids), User.status == "active", real_users_clause())
    clause = await visible_users_clause(session, actor)
    if clause is not None:
        stmt = stmt.where(clause)
    return set((await session.execute(stmt)).scalars())


async def usable_by_viewers(session: AsyncSession, actor: User, ids: Iterable[int]) -> set[int]:
    """The ids among *ids* that every viewer (:func:`viewers`) may name: :func:`usable_users` for each."""
    allowed = set(ids)
    for viewer in await viewers(session, actor):
        allowed = await usable_users(session, viewer, allowed)
    return allowed
