"""Who issues of a project may be assigned to, by whom: the check behind every create and change of an assignee.

Two existing rules, both required:

- the people the project's issues can be assigned to
  (``ProjectService.assignable_users_clause``, the list the assignee pickers
  offer: a membership of the user's own, a real account); a service account
  that is a member qualifies;
- the users a write may name (``nameable_users.usable_by_viewers``: active,
  and listable by the actor and by the person an agent works for).

``IssueService.create`` and ``update`` run :func:`check_assignee`, so every
entry point (REST, MCP, bulk edit, passage links, recurring tasks) gets it.
A recurring pattern is held to the same rule when it is saved
(:func:`assignable_ids` for its rotation), and a moved issue keeps its
assignee only when the rule holds in the target project.
A user who reaches the project only through a group is not assignable there,
as the pickers do not offer them either.
The refusal is one 422 whatever the reason, so it reveals neither whether the
user exists nor why they may not be assigned.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import nameable_users

logger = logging.getLogger(__name__)

#: The code of the one refusal of an assignee.
CODE_INVALID_ASSIGNEE = "invalid_assignee"


async def assignable_ids(session: AsyncSession, project: Project, user_ids: Iterable[int], actor: User) -> set[int]:
    """The ids among *user_ids* that *actor* may assign issues of *project* to (both rules of the module docstring)."""
    ids = set(user_ids)
    if not ids:
        return set()
    return await nameable_users.usable_by_viewers(session, actor, await _on_project(session, project, ids))


async def previewed_assignable_ids(session: AsyncSession, project: Project, user_ids: Iterable[int]) -> set[int]:
    """The ids among *user_ids* that a member of *project* may assign its issues to.

    Asks for no actor, so it is only for telling what a future member could
    do; a write goes through :func:`assignable_ids`.
    """
    members = await _on_project(session, project, set(user_ids))
    return set(await session.scalars(select(User.id).where(User.id.in_(members), User.status == "active")))


async def _on_project(session: AsyncSession, project: Project, ids: set[int]) -> set[int]:
    # Imported here: project_service imports the services this module serves.
    from specivo.services.project_service import ProjectService

    clause = ProjectService().assignable_users_clause(project)
    return set(await session.scalars(select(User.id).where(User.id.in_(ids), clause)))


async def is_assignable(session: AsyncSession, project: Project, user_id: int, actor: User) -> bool:
    """Whether *actor* may assign issues of *project* to user *user_id*."""
    return user_id in await assignable_ids(session, project, {user_id}, actor)


async def check_assignee(
    session: AsyncSession, project: Project, user_id: int, actor: User, *, field: str = "assigned_to_id"
) -> None:
    """422 ``invalid_assignee`` on *field* unless :func:`is_assignable`; one message whatever the reason."""
    if not await is_assignable(session, project, user_id, actor):
        raise AppError(
            code=CODE_INVALID_ASSIGNEE,
            message=_("This user cannot be assigned issues in this project."),
            status_code=422,
            field=field,
        )


def assignee_choices(members: list[dict], keep: Iterable[int | None] = ()) -> list[dict]:
    """The rows of ``ProjectService.list_members`` an assignee picker offers: active members, and those in *keep*.

    *keep* holds the values a form already shows (a pattern's default
    assignee and rotation), so an inactive one stays visible as the current
    value instead of vanishing from its select.
    """
    kept = {uid for uid in keep if uid is not None}
    return [m for m in members if m.get("is_active", True) or m.get("user_id") in kept]


async def assignable_or_none(session: AsyncSession, project: Project, user_id: int | None, actor: User) -> int | None:
    """*user_id* when :func:`is_assignable`, else None (logged): for writers that must not stop, like a series."""
    if user_id is None or await is_assignable(session, project, user_id, actor):
        return user_id
    logger.warning("User %s cannot be assigned issues in %s; left unassigned", user_id, project.key)
    return None
