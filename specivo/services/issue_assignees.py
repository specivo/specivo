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
The refusal is one 422 whatever the reason, so it reveals neither whether the
user exists nor why they may not be assigned.
"""

from __future__ import annotations

import logging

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


async def is_assignable(session: AsyncSession, project: Project, user_id: int, actor: User) -> bool:
    """Whether *actor* may assign issues of *project* to user *user_id* (both rules of the module docstring)."""
    from specivo.services.project_service import ProjectService

    member = await session.scalar(
        select(User.id).where(User.id == user_id, ProjectService().assignable_users_clause(project))
    )
    if member is None:
        return False
    return bool(await nameable_users.usable_by_viewers(session, actor, {user_id}))


async def check_assignee(session: AsyncSession, project: Project, user_id: int, actor: User) -> None:
    """422 ``invalid_assignee`` unless :func:`is_assignable`; one message whatever the reason."""
    if not await is_assignable(session, project, user_id, actor):
        raise AppError(
            code=CODE_INVALID_ASSIGNEE,
            message=_("This user cannot be assigned issues in this project."),
            status_code=422,
            field="assigned_to_id",
        )


async def assignable_or_none(session: AsyncSession, project: Project, user_id: int | None, actor: User) -> int | None:
    """*user_id* when :func:`is_assignable`, else None (logged): for writers that must not stop, like a series."""
    if user_id is None or await is_assignable(session, project, user_id, actor):
        return user_id
    logger.warning("User %s cannot be assigned issues in %s; left unassigned", user_id, project.key)
    return None
