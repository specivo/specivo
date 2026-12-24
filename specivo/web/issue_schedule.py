"""The web side of the scheduling cascade: the reschedule preview dialog and the issue page's conflict notice.

The preview dialog (``pages/_reschedule_preview.html`` and
``frontend/js/modules/reschedule-preview.js``) asks
``/partials/scheduling/preview/`` for the plan of a date change and shows it
as HTML rendered here. The plan comes from the same service as
``POST /api/v1/scheduling/preview/``, so it lists only issues the reader may
see and nothing that depends on the others: a follower whose dates depend on
a hidden issue "may move" (no dates), and one line says hidden issues follow
(no count).

The conflict notice tells the reader of an issue page that the issue starts
before a predecessor ends ("Starts before ACME-12 ends, 2 days short"); its
"Fix dates" button opens the dialog with the smallest move that ends the
conflict.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services.scheduling_requests import issue_conflicts

if TYPE_CHECKING:
    from specivo.models.issue import Issue
    from specivo.models.user import User
    from specivo.schemas.scheduling import SchedulePlanOut
    from specivo.services.scheduling_service import ScheduleConflict


@dataclass(frozen=True, slots=True)
class BlockedRow:
    """A visible issue the cascade would move but the reader may not, with the reason in words."""

    issue: str
    subject: str
    reason: str


@dataclass(frozen=True, slots=True)
class ConflictNotice:
    """One predecessor the issue starts too early for: its key and how many days short the issue is."""

    predecessor: str
    days_short: int
    earliest_start: date


def _block_reason(reason: str, message: str | None) -> str:
    """Why an issue blocks the cascade, in words; a workflow rule's own message when it has one."""
    from specivo.core.i18n import gettext as _

    if reason == "workflow_rule" and message:
        return message
    reasons = {
        "not_permitted": _("You may not edit this issue."),
        "workflow_rule": _("A workflow rule refuses the change."),
        "on_behalf_of_not_permitted": _("The person the agent works for may not edit this issue."),
        "on_behalf_of_inactive": _("The person the agent works for is inactive."),
    }
    return reasons.get(reason, _("This issue cannot be moved."))


def plan_view(plan: SchedulePlanOut, requested: set[str]) -> dict[str, Any]:
    """What the dialog's plan template needs from *plan*, whose requested issues are *requested* (keys).

    ``followers`` are the moves of issues that were not requested (the
    cascade). ``simple`` is true when the change moves nothing else, nothing
    blocks it and nothing hidden follows it: the page then saves without
    showing the dialog. ``move_count`` and ``requested_count`` give the
    confirmation shown after the reload: every issue the cascade moves, or
    only the requested ones that change ("Change only").
    """
    followers = [m for m in plan.moves if m.issue not in requested]
    unsure = bool(plan.may_move) or plan.hidden_affected
    return {
        "plan": plan,
        "followers": followers,
        "blocked": [BlockedRow(b.issue, b.subject, _block_reason(b.reason, b.message)) for b in plan.blocked],
        "move_count": len(plan.moves),
        "requested_count": sum(1 for m in plan.moves if m.issue in requested),
        "simple": not followers and not plan.blocked and not unsure,
    }


def conflict_notices(conflicts: list[ScheduleConflict], issue_key: str) -> list[ConflictNotice]:
    """The conflicts where the issue *issue_key* is the successor, each with the days it is short."""
    return [
        ConflictNotice(c.predecessor_ref, (c.earliest_start - c.start).days, c.earliest_start)
        for c in conflicts
        if c.successor_ref == issue_key and c.earliest_start > c.start
    ]


def minimal_fix(issue: Issue, notices: list[ConflictNotice]) -> dict[str, str] | None:
    """The smallest change that ends every conflict of *notices*: start on the latest earliest start.

    The issue keeps its duration, so the due date moves by as many days as
    the start. None when there is nothing to fix or the move would leave the
    calendar.
    """
    if not notices or issue.start_date is None:
        return None
    start = max(n.earliest_start for n in notices)
    change = {"issue": issue.display_key, "start_date": start.isoformat()}
    if issue.due_date is not None:
        try:
            change["due_date"] = (issue.due_date + timedelta(days=(start - issue.start_date).days)).isoformat()
        except OverflowError:
            return None
    return change


async def schedule_notice_context(db: AsyncSession, user: User, issue: Issue, *, can_edit: bool) -> dict[str, Any]:
    """The issue page's conflict notice: the predecessors the issue starts before, and the fix (for an editor).

    Nothing is loaded for an anonymous visitor or an issue without a start
    date (a constraint needs one).
    """
    if user.is_anonymous or issue.start_date is None:
        return {"schedule_conflicts": [], "schedule_fix": None}
    # The scheduling service reloads the issues it reads fresh (populate_existing), which would
    # unload the relationships the page has loaded on *issue* (tracker, status, ...). A session of
    # its own on the same connection or engine reads the same rows and leaves the page's alone.
    # Two things follow: it holds a second pool connection for this short read, and it sees only
    # committed rows. Fine for a GET page; call it before anything is written in the request.
    async with AsyncSession(bind=db.bind, expire_on_commit=False) as side:
        found = await issue_conflicts(side, user, issue)
    notices = conflict_notices(found, issue.display_key)
    return {
        "schedule_conflicts": notices,
        "schedule_fix": minimal_fix(issue, notices) if can_edit else None,
    }


def bulk_dates_config() -> dict[str, Any]:
    """The issue list's bulk date form texts (``frontend/js/modules/issue-bulk-dates.js``)."""
    from specivo.core.i18n import gettext as _
    from specivo.web.boards import plural_forms

    return {
        "i18n": {
            "selected": plural_forms("%(num)s issue selected", "%(num)s issues selected"),
            "none": _("No issues selected"),
            "where": _("The date fields are above the table."),
            "pickIssue": _("Select at least one issue."),
            "pickDate": _("Enter a start date, a due date or both."),
            "failed": _("Some dates could not be saved. Reload the page to see what changed."),
            "saved": _("Dates saved."),
        },
    }


async def bulk_dates_for(
    db: AsyncSession, user: User, project_id: int, *, list_view: bool = True
) -> dict[str, Any] | None:
    """The bulk date form for a reader with ``edit_issues`` in the project, else None (no checkboxes either).

    Only the list view has rows to select; the board gets None.
    """
    if user.is_anonymous or not list_view:
        return None
    from specivo.services.permission_service import Permission, check_permission

    if not await check_permission(user, project_id, Permission.EDIT_ISSUES, db):
        return None
    return bulk_dates_config()
