"""The REST and MCP surface of the scheduling cascade: requests by issue key in, plans out.

:class:`~specivo.services.scheduling_service.SchedulingService` works on
issue ids. This module turns the keys a caller names into changes (each
issue must be visible to the caller, else 404 like any issue route) and a
:class:`~specivo.services.scheduling_service.Plan` into the response shape,
adding each listed issue's subject. A plan lists only issues the caller may
see, so the subjects added are of visible issues only.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError, ConflictError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.rate_limit import RateLimiter
from specivo.models.issue import Issue
from specivo.models.relation import IssueRelation
from specivo.models.user import User
from specivo.schemas.scheduling import (
    BlockedIssueOut,
    MaybeMoveOut,
    ScheduleChangeIn,
    ScheduleConflictOut,
    ScheduledMoveOut,
    SchedulePlanOut,
)
from specivo.services.scheduling_planner import Change, Mode
from specivo.services.scheduling_service import Plan, PlannedMove, ScheduleConflict, SchedulingService

_scheduling = SchedulingService()
logger = logging.getLogger(__name__)


def _out_of_calendar() -> ValidationError:
    """A plan that would move a date past the calendar (year 1 or 9999): refused, never a 500."""
    return ValidationError(_("The new dates would fall outside the calendar."), field="changes")


# Per user, not per address: people behind one proxy must not share a budget. REST, the web
# dialog and the MCP tool count against the same buckets, so switching surfaces buys nothing:
# a refused apply tells whether a hidden issue would move (ADR 0004), so its pace is capped.
PREVIEW_RATE_LIMIT = ("schedule_preview", 60, 60)
APPLY_RATE_LIMIT = ("schedule_apply", 30, 60)


async def spend(user: User, limit: tuple[str, int, int]) -> None:
    """Count one call in *user*'s bucket of *limit* (key, calls, seconds); 429 ``rate_limit_exceeded`` when over.

    For callers without a request (the MCP tool); the HTTP routes use ``enforce_rate_limit`` with the same
    bucket so they also send the rate-limit headers.
    """
    allowed, _remaining, retry_after = await RateLimiter(*limit).check(str(user.id))
    if not allowed:
        raise AppError(
            code="rate_limit_exceeded",
            message=f"Too many schedule requests. Try again in {retry_after} second(s).",
            status_code=429,
            details={"retry_after": retry_after},
        )


@dataclass(frozen=True, slots=True)
class RequestedChange:
    """A change as a caller names it: an issue key and the new dates (None keeps a date).

    *lock_version*, when given, is the version of the issue the dates were
    based on: an issue changed since then is refused (409), so dates worked
    out from a stale picture of it (a dragged bar) are never planned.
    """

    issue_ref: str
    start: date | None = None
    due: date | None = None
    lock_version: int | None = None


def requested_changes(changes: Iterable[ScheduleChangeIn]) -> list[RequestedChange]:
    """The changes of a preview or apply body (REST and the web dialog alike)."""
    return [RequestedChange(c.issue, c.start_date, c.due_date, c.lock_version) for c in changes]


def _changed_meanwhile(issue_ref: str) -> ConflictError:
    return ConflictError(
        _("%(key)s was changed meanwhile. Look at its current dates and try again.") % {"key": issue_ref},
        field="changes",
    )


async def resolve_changes(session: AsyncSession, user: User, requested: Sequence[RequestedChange]) -> list[Change]:
    """The changes of *requested* by issue id; an issue *user* may not see is 404, as everywhere.

    A change naming a ``lock_version`` the issue no longer has is 409 ``conflict_lock_version``.
    """
    from specivo.services.issue_service import IssueService

    issues = IssueService()
    out: list[Change] = []
    for item in requested:
        issue = await issues.get_by_display_key(session, item.issue_ref.strip(), user=user)
        if item.lock_version is not None and item.lock_version != issue.lock_version:
            raise _changed_meanwhile(item.issue_ref.strip())
        out.append(Change(issue.id, item.start, item.due))
    return out


async def preview(session: AsyncSession, user: User, requested: Sequence[RequestedChange], mode: str) -> Plan:
    """The plan of *requested* for *user*; writes nothing."""
    changes = await resolve_changes(session, user, requested)
    try:
        return await _scheduling.plan(session, user, changes, Mode(mode))
    except OverflowError:
        raise _out_of_calendar() from None


async def apply(
    session: AsyncSession, user: User, requested: Sequence[RequestedChange], mode: str, plan_token: str
) -> Plan:
    """Apply *requested* when the plan still has *plan_token* (409 ``plan_changed`` otherwise); all or nothing."""
    changes = await resolve_changes(session, user, requested)
    try:
        return await _scheduling.apply(session, user, changes, Mode(mode), plan_token)
    except OverflowError:
        raise _out_of_calendar() from None


async def subjects(session: AsyncSession, issue_ids: Iterable[int]) -> dict[int, str]:
    """The subject of each issue of *issue_ids*, in one query."""
    ids = set(issue_ids)
    if not ids:
        return {}
    rows = await session.execute(select(Issue.id, Issue.subject).where(Issue.id.in_(ids)))
    return {issue_id: subject for issue_id, subject in rows.all()}


async def plan_out(session: AsyncSession, plan: Plan, *, applied: bool) -> SchedulePlanOut:
    """*plan* in the response shape, with the subject of every issue it lists (all of them visible)."""
    names = await subjects(session, listed_ids(plan))
    return SchedulePlanOut(
        mode="shift" if plan.mode is Mode.SHIFT else "push",
        applied=applied,
        applicable=plan.applicable,
        moves=[_move_out(m, names) for m in plan.moves],
        derived=[_move_out(m, names) for m in plan.derived],
        blocked=[
            BlockedIssueOut(issue=b.issue_ref, subject=names.get(b.issue_id, ""), reason=b.reason, message=b.message)
            for b in plan.blocked
        ],
        may_move=[MaybeMoveOut(issue=m.issue_ref, subject=names.get(m.issue_id, "")) for m in plan.may_move],
        hidden_affected=plan.hidden_affected,
        conflicts_remaining=conflicts_out(plan.conflicts_remaining),
        plan_token=plan.plan_token,
    )


def listed_ids(plan: Plan) -> set[int]:
    """The ids of the issues *plan* lists by key: moves, derived parents, may-move and visible blocked issues."""
    moved = {m.issue_id for m in (*plan.moves, *plan.derived)}
    return moved | {m.issue_id for m in plan.may_move} | {b.issue_id for b in plan.blocked}


def conflicts_out(conflicts: Iterable[ScheduleConflict]) -> list[ScheduleConflictOut]:
    """Broken ``precedes`` constraints in the response shape."""
    return [
        ScheduleConflictOut(
            predecessor=c.predecessor_ref,
            successor=c.successor_ref,
            delay=c.delay,
            earliest_start=c.earliest_start,
            start_date=c.start,
        )
        for c in conflicts
    ]


async def issue_conflicts(session: AsyncSession, user: User, issue: Issue) -> list[ScheduleConflict]:
    """The ``precedes`` constraints *issue* breaks now, as predecessor or successor, between issues *user* sees.

    The check never fails the edit it reports on: dates a relation's delay
    would push past the calendar are logged and leave the list empty.
    """
    try:
        return await _scheduling.conflicts(session, user, [issue.id])
    except OverflowError:
        logger.warning("Schedule conflicts of issue %s fall outside the calendar", issue.id)
        return []


async def relation_conflicts(session: AsyncSession, user: User, relation: IssueRelation) -> list[ScheduleConflict]:
    """The ``precedes`` constraints either end of *relation* breaks now, between issues *user* sees (as above)."""
    try:
        return await _scheduling.conflicts(session, user, [relation.issue_from_id, relation.issue_to_id])
    except OverflowError:
        logger.warning("Schedule conflicts of relation %s fall outside the calendar", relation.id)
        return []


def _move_out(move: PlannedMove, names: dict[int, str]) -> ScheduledMoveOut:
    return ScheduledMoveOut(
        issue=move.issue_ref,
        subject=names.get(move.issue_id, ""),
        old_start_date=move.old_start,
        old_due_date=move.old_due,
        start_date=move.new_start,
        due_date=move.new_due,
        delta_days=move.delta_days,
        because=move.because,
        because_issue=move.because_ref,
        delay=move.delay,
    )
