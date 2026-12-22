"""Why an occurrence of a recurring pattern was skipped, as text for people and for agents.

A skip a person or agent saved has no ``reason``. One the generator recorded
carries the refusal code: the pattern's author is not active
(``author_inactive``) or lacks a permission (``author_not_permitted``, with
``add_issues`` or ``set_issues_private``), or the person a pattern's agent works for was refused
(``on_behalf_of_not_permitted`` or ``on_behalf_of_inactive``), or that agent
now works for another person than when it saved the pattern
(``on_behalf_of_reassigned``, no permission). The same three refusals of the
agent that saved the pattern last, when it is not the author, are
``last_writer_not_permitted``, ``last_writer_inactive`` and
``last_writer_reassigned``: the text names that agent's last save, so a
series stopped by an edit is told from one stopped by its author (the web
page shows who saved the pattern last). With
``*_not_permitted`` of a person it names the permission the person lacks
(``add_issues`` or ``set_issues_private``; NULL on rows older than that column
whose cause is unknown). See :mod:`specivo.services.recurring_generation`.

The refusal says something about one member's permissions or account state,
which only administrators saw before (in the audit log). So only a caller who
may act on it, by managing the project's recurring tasks, sees it
(:func:`may_see_skip_detail`); everybody else who may view issues sees that the
generator skipped the occurrence, as :data:`GENERIC_REASON`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from specivo.core.i18n import LazyString
from specivo.core.i18n import gettext_lazy as _l
from specivo.models.recurrence_exception import (
    REASON_AUTHOR_INACTIVE,
    REASON_AUTHOR_NOT_PERMITTED,
    REASON_ISSUE_TRACKING_OFF,
    REASON_LAST_WRITER_INACTIVE,
    REASON_LAST_WRITER_NOT_PERMITTED,
    REASON_LAST_WRITER_REASSIGNED,
    REASON_ON_BEHALF_OF_REASSIGNED,
    REASON_TEMPLATE_STATUS_NOT_ALLOWED,
)
from specivo.services import agent_read_guard
from specivo.services.acting_principal import CODE_INACTIVE, CODE_NOT_PERMITTED
from specivo.services.api_key_scope import admin_reaches
from specivo.services.permission_service import Permission

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.recurrence_exception import RecurrenceException
    from specivo.models.user import User

#: The reason a caller without :func:`may_see_skip_detail` sees for a skip the generator recorded.
GENERIC_REASON = "generator"

_SAVED = _l("Skipped by a person or agent")
_GENERIC = _l("Skipped by the generator")

#: (reason, missing permission) -> the text the web occurrence list shows.
_LABELS: dict[tuple[str, str | None], LazyString] = {
    (CODE_INACTIVE, None): _l("The person the agent works for is not active"),
    (CODE_NOT_PERMITTED, "add_issues"): _l("The person the agent works for may not add issues"),
    (CODE_NOT_PERMITTED, "set_issues_private"): _l("The person the agent works for may not make issues private"),
    (CODE_NOT_PERMITTED, None): _l("The person the agent works for lacks a permission"),
    (REASON_ON_BEHALF_OF_REASSIGNED, None): _l(
        "The agent now works for another person than the one it saved the pattern for"
    ),
    (REASON_LAST_WRITER_INACTIVE, None): _l("The person the agent that saved the pattern last works for is not active"),
    (REASON_LAST_WRITER_NOT_PERMITTED, "add_issues"): _l(
        "The person the agent that saved the pattern last works for may not add issues"
    ),
    (REASON_LAST_WRITER_NOT_PERMITTED, "set_issues_private"): _l(
        "The person the agent that saved the pattern last works for may not make issues private"
    ),
    (REASON_LAST_WRITER_NOT_PERMITTED, None): _l(
        "The person the agent that saved the pattern last works for lacks a permission"
    ),
    (REASON_LAST_WRITER_REASSIGNED, None): _l(
        "The agent that saved the pattern last now works for another person than the one it saved it for"
    ),
    (REASON_AUTHOR_INACTIVE, None): _l("The pattern's author is not active"),
    (REASON_AUTHOR_NOT_PERMITTED, "add_issues"): _l("The pattern's author may not add issues"),
    (REASON_AUTHOR_NOT_PERMITTED, "set_issues_private"): _l("The pattern's author may not make issues private"),
    (REASON_AUTHOR_NOT_PERMITTED, None): _l("The pattern's author lacks a permission"),
    (REASON_TEMPLATE_STATUS_NOT_ALLOWED, None): _l(
        "The workflow no longer allows the author or the person they work for to create issues in the template status"
    ),
    (REASON_ISSUE_TRACKING_OFF, None): _l("Issue tracking is off in the project"),
}

#: Generator skips a take-over does not clear: they are about the project, not the author or a writer.
_NOT_CLEARED_BY_TAKE_OVER = frozenset({None, GENERIC_REASON, REASON_ISSUE_TRACKING_OFF})


@dataclass(frozen=True)
class SkipView:
    """A skipped occurrence as one caller may see it."""

    occurrence_at: datetime
    reason: str | None
    missing_permission: str | None
    #: When the skip was last recorded (:func:`take_over_suggested`); not part of what the caller sees.
    recorded_at: datetime | None = field(default=None, compare=False)


async def may_see_skip_detail(session: AsyncSession, user: User, project_id: int) -> bool:
    """Whether *user* may see why the generator skipped an occurrence (``manage_recurring_tasks``, or admin).

    An agent sees it only while its person holds the permission too (``agent_read_guard.holds``).
    """
    if admin_reaches(user, project_id):
        return True
    return await agent_read_guard.holds(session, user, Permission.MANAGE_RECURRING_TASKS, project_id)


def skip_views(skips: list[RecurrenceException], *, detailed: bool) -> list[SkipView]:
    """*skips* as a caller sees them: with the refusal when *detailed*, else a generator skip says only that."""
    views = []
    for skip in skips:
        if detailed or skip.reason is None:
            views.append(SkipView(skip.occurrence_at, skip.reason, skip.missing_permission, skip.updated_at))
        else:
            views.append(SkipView(skip.occurrence_at, GENERIC_REASON, None, skip.updated_at))
    return views


def take_over_suggested(skips: list[SkipView], since: datetime | None = None) -> bool:
    """Whether *skips* (as the caller sees them) hold a refusal a take-over clears, recorded after *since*.

    Every refusal of the author or a writer is cleared by a take-over: the
    caller becomes the author and the last writer, checked for themselves.
    Issue tracking switched off is not (the project's setting). A caller
    without :func:`may_see_skip_detail` sees no refusal (:data:`GENERIC_REASON`).
    *since* is the pattern's last save (``updated_at``; a generation run
    leaves it alone): a refusal recorded before a take-over or an edit was
    about the author or writer of then, so only newer ones count, and the
    new author is not told to take over their own series.
    """
    return any(
        skip.reason not in _NOT_CLEARED_BY_TAKE_OVER
        and (since is None or skip.recorded_at is None or skip.recorded_at > since)
        for skip in skips
    )


def skip_reason_label(skip: SkipView) -> LazyString:
    """The translatable text saying why *skip* was skipped (rendered in the active locale)."""
    if skip.reason is None:
        return _SAVED
    return _LABELS.get((skip.reason, skip.missing_permission), _GENERIC)


def skip_reason_text(skip: SkipView) -> str:
    """The reason of *skip* for an agent: the refusal code and the missing permission, or ``saved``."""
    if skip.reason is None:
        return "saved"
    if skip.missing_permission is None:
        return skip.reason
    return f"{skip.reason}, missing {skip.missing_permission}"
