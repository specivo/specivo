"""The two rules every issue read adds to the roles: the issue tracking module, and an agent's person.

``IssueService`` decides from roles and private issues what a reader may see
(``visible_issues_clause``, ``project_visible_issues_clause``, ``is_visible``).
On top of that, for every reader:

1. **The module switch.** In a project whose ``issue_tracking`` module is
   off, nobody reads an issue, administrators included, as for wiki pages
   and meetings: the project answers like a project without issues (404 for
   one issue, nothing in lists, searches and counts).
2. **An agent's person.** An agent working for a person reads only the
   issues both it and that person may see (``acting_principal.read_binding``):
   it never shows its person an issue the person could not open. A missing
   or inactive person reads nothing.

The helpers take the reader's own rule as a callable, so ``IssueService``
keeps a single definition of what roles show and applies it to the agent
and to its person alike.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from sqlalchemy import and_, false

from specivo.services import acting_principal
from specivo.services.issue_module_clause import ISSUE_MODULE, module_on_clause

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.models.issue import Issue
    from specivo.models.user import User

#: A reader's own rule as a predicate over ``issues``; None for no limit (an administrator).
ClauseRule = Callable[["User"], Awaitable["ColumnElement[bool] | None"]]
#: A reader's own rule for one loaded issue.
IssueRule = Callable[["User"], Awaitable[bool]]


async def module_on(session: AsyncSession, project_id: int) -> bool:
    """Whether the issue tracking module is on in *project_id* (read once per session, ``enabled_module_cache``)."""
    from specivo.services.enabled_module_cache import projects_with_module

    return project_id in await projects_with_module(session, (project_id,), ISSUE_MODULE)


async def require_module(session: AsyncSession, project_id: int) -> None:
    """Raise ``NotFoundError`` (404) when the issue tracking module is off in *project_id*: it has no issue pages."""
    if not await module_on(session, project_id):
        from specivo.core.exceptions import NotFoundError
        from specivo.core.i18n import gettext as _

        raise NotFoundError(_("Issue tracking is not enabled for this project"))


async def require_module_to_create(session: AsyncSession, project_id: int, *, checked: bool = True) -> None:
    """Raise ``PermissionDeniedError`` (403) for a new issue where issue tracking is off; nothing unless *checked*."""
    if checked and not await module_on(session, project_id):
        from specivo.core.exceptions import PermissionDeniedError
        from specivo.core.i18n import gettext as _

        raise PermissionDeniedError(_("Issue tracking is not enabled for this project"))


async def narrowed_clause(
    session: AsyncSession, user: User, rule: ClauseRule, *, bind: bool = True
) -> ColumnElement[bool]:
    """*rule* for *user*, with the module on, and for an agent *rule* for its person too; never None.

    *bind* False leaves the person out: for a caller that composes a wider
    rule per reader itself (:func:`for_both`), such as time entries.
    """
    narrowed = await for_both(session, user, rule) if bind else await rule(user)
    return module_on_clause() if narrowed is None else and_(module_on_clause(), narrowed)


def own_ids(reader: User, user: User) -> tuple[int, ...]:
    """Whose rows count as *reader*'s own in :func:`for_both` for *user*: the agent's own count as its person's too."""
    return (reader.id,) if reader.id == user.id else (reader.id, user.id)


async def for_both(session: AsyncSession, user: User, rule: ClauseRule) -> ColumnElement[bool] | None:
    """*rule* for *user* and, for an agent working for a person, for that person too (None: no limit).

    Each reader is judged by the whole *rule*, so an exception it makes for
    a reader's own rows (a time entry its author logged) applies to that
    reader only. The agent's own rows count as the person's only for a rule
    that passes :func:`own_ids` (time entries, AI usage), as an agent's
    writes do; issue visibility counts the person's own issues only, never
    those of the person's agents. A person who is not active admits nothing.
    """
    own = await rule(user)
    binding = await acting_principal.read_binding(session, user)
    if binding is None:
        return own
    if binding.person is None:
        return false()
    person = await rule(binding.person)
    if own is None:
        return person
    return own if person is None else and_(own, person)


async def sees_issue(session: AsyncSession, issue: Issue, user: User, rule: IssueRule) -> bool:
    """Whether *user* may see the loaded *issue*: module on, *rule* for *user*, and for an agent its person."""
    if not await module_on(session, issue.project_id):
        return False
    if not await rule(user):
        return False
    binding = await acting_principal.read_binding(session, user)
    if binding is None:
        return True
    return binding.person is not None and await rule(binding.person)
