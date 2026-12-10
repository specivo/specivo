"""MCP tools: reschedule an issue with a preview, and the dates and schedule conflicts of the issue tools.

``specivo_reschedule`` plans a date change and the moves of the issues that
follow it (``precedes``) with ``dry_run=true``, and applies exactly that plan
with ``dry_run=false`` and the ``plan_token`` the preview printed. The rules
are :mod:`specivo.services.scheduling_service`'s; a plan names only issues
the caller may see, a dry run prints nothing that depends on the others
(``may move`` lines without dates, one ``hidden:`` line without a count), and
subjects are one-lined. A refused apply still leaves its tool row: the call
is rolled back first, then the row is written and committed.
"""

from __future__ import annotations

import re
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError, ValidationError
from specivo.mcp.tools._common import _issue_svc, _log_tool
from specivo.mcp.untrusted import one_line
from specivo.models.issue import Issue
from specivo.models.user import User
from specivo.services import scheduling_requests
from specivo.services.scheduling_requests import RequestedChange
from specivo.services.scheduling_service import (
    CODE_BLOCKED,
    CODE_PLAN_CHANGED,
    Plan,
    PlannedMove,
    ScheduleConflict,
)
from specivo.services.security_audit_service import AuditEvent

#: What the plan lines say for a date an issue does not have.
_NO_DATE = "none"

#: The one date shape the tools take (``date.fromisoformat`` alone also takes ``20261208`` and week dates).
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def parse_issue_date(value: str | None, field: str) -> date | None:
    """An ISO date (``2026-12-08``) given to a tool as text; None for None or ``""``. A plain date: no time zone."""
    if value is None or not value.strip():
        return None
    try:
        if not _ISO_DATE.fullmatch(value.strip()):
            raise ValueError(value)
        return date.fromisoformat(value.strip())
    except ValueError:
        raise ValidationError(
            f"{field} must be an ISO date such as 2026-12-08, not {value[:40]!r}", field=field
        ) from None


def issue_date_fields(start_date: str | None, due_date: str | None) -> dict[str, date | None]:
    """The date fields an issue tool call sets: omitted (None) stays, ``""`` clears, else the parsed date."""
    out: dict[str, date | None] = {}
    for name, value in (("start_date", start_date), ("due_date", due_date)):
        if value is not None:
            out[name] = parse_issue_date(value, name)
    return out


def dates_line(issue: Issue) -> str:
    """``\nDates: start..due`` for an issue with a date, else ``""`` (a line to append to a tool answer)."""
    if issue.start_date is None and issue.due_date is None:
        return ""
    return f"\nDates: {_span(issue.start_date, issue.due_date)}"


async def dates_answer(session: AsyncSession, user: User, issue: Issue, *, sent: bool) -> str:
    """What an update that *sent* dates adds to its answer: the dates, and the schedule conflicts they leave."""
    if not sent:
        return ""
    conflicts = await schedule_conflict_line(session, user, issue)
    return f"\nDates: {_span(issue.start_date, issue.due_date)}" + (f"\n{conflicts}" if conflicts else "")


async def schedule_conflict_line(session: AsyncSession, user: User, issue: Issue) -> str | None:
    """``Schedule conflicts: ...`` for the ``precedes`` constraints *issue*'s dates break; None when none."""
    conflicts = await scheduling_requests.issue_conflicts(session, user, issue)
    if not conflicts:
        return None
    parts = "; ".join(_conflict_text(c) for c in conflicts)
    fixes = ", ".join(f'specivo_reschedule(issue_ref="{p}")' for p in sorted({c.predecessor_ref for c in conflicts}))
    return f"Schedule conflicts: {parts}. To move the followers, preview {fixes}."


async def _reschedule(
    session: AsyncSession,
    user: User,
    issue_ref: str,
    start_date: str | None,
    due_date: str | None,
    mode: str,
    dry_run: bool,
    plan_token: str | None,
) -> str:
    _check_reschedule_args(start_date, due_date, dry_run, plan_token)
    issue = await _issue_svc.get_by_display_key(session, issue_ref, user=user)
    requested = [
        RequestedChange(
            issue.display_key, parse_issue_date(start_date, "start_date"), parse_issue_date(due_date, "due_date")
        )
    ]
    details = {"issue_ref": issue.display_key, "mode": mode, "dry_run": dry_run}
    project_id = issue.project_id  # read before a rollback expires the issue
    # The same per-user buckets as REST and the web dialog: a refused apply is an oracle (ADR 0004).
    await scheduling_requests.spend(
        user, scheduling_requests.PREVIEW_RATE_LIMIT if dry_run else scheduling_requests.APPLY_RATE_LIMIT
    )
    if dry_run:
        plan = await scheduling_requests.preview(session, user, requested, mode)
    else:
        try:
            plan = await scheduling_requests.apply(session, user, requested, mode, (plan_token or "").strip())
        except AppError as exc:
            # The refusal rolls the call back (and releases its row locks); its tool row is then written and
            # committed on its own, so a refused apply still shows on the agent session's timeline.
            await session.rollback()
            await session.refresh(user)
            await _log_tool(
                session,
                user,
                AuditEvent.ISSUE_UPDATED,
                "reschedule",
                {**details, "refused": exc.code},
                project_id=project_id,
            )
            await session.commit()
            raise _apply_error(exc) from exc
    await _log_tool(
        session,
        user,
        AuditEvent.ISSUE_READ if dry_run else AuditEvent.ISSUE_UPDATED,
        "reschedule",
        {**details, "moved": len(plan.moves)},
        project_id=issue.project_id,
    )
    subjects = await scheduling_requests.subjects(session, scheduling_requests.listed_ids(plan))
    if dry_run:
        return "\n".join(_preview_lines(plan, issue.display_key, subjects))
    return "\n".join(_applied_lines(plan, subjects))


def _check_reschedule_args(start_date: str | None, due_date: str | None, dry_run: bool, plan_token: str | None) -> None:
    """Refuse an apply without its token, and ``""`` for a date (that keeps nothing here: it clears elsewhere)."""
    if not dry_run and not (plan_token or "").strip():
        raise ValidationError(
            "plan_token is required to apply: call with dry_run=true first and pass the token it prints.",
            field="plan_token",
        )
    for name, value in (("start_date", start_date), ("due_date", due_date)):
        if value is not None and not value.strip():
            raise ValidationError(
                f"{name} '' is not a date: omit it to keep the date, or clear it with specivo_update_issue.",
                field=name,
            )


def _apply_error(exc: AppError) -> AppError:
    """An apply refusal with what the agent needs to act on: the visible blocked issues, or "preview again"."""
    if exc.code == CODE_PLAN_CHANGED:
        return AppError(
            exc.code,
            f"{exc.code}: {exc.message} Call again with dry_run=true for a fresh plan_token.",
            exc.status_code,
        )
    if exc.code == CODE_BLOCKED and exc.details is not None:
        blocked = [f"blocked: {b['issue']} ({b['reason']})" for b in exc.details.get("blocked", [])]
        hidden = ["hidden: an issue you may not see would have to move"] if exc.details.get("hidden_blocked") else []
        extra = [*blocked, *hidden]
        return AppError(exc.code, f"{exc.code}: {exc.message} " + "; ".join(extra), exc.status_code)
    return exc


def _preview_lines(plan: Plan, issue_ref: str, subjects: dict[int, str]) -> list[str]:
    lines = [f"Plan for {issue_ref} (mode {plan.mode}; dry run, nothing changed)."]
    lines.append(f"Moves ({len(plan.moves)}):" if plan.moves else "Moves: none (the dates already hold).")
    lines.extend(f"  {_move_line(m, subjects)}" for m in plan.moves)
    derived = plan.derived
    if derived:
        lines.append("Parents whose dates follow from their children (not written):")
        lines.extend(
            f"  {m.issue_ref} {_span(m.old_start, m.old_due)} -> {_span(m.new_start, m.new_due)}" for m in plan.derived
        )
    lines.extend(f"blocked: {b.issue_ref} ({b.reason}): {one_line(subjects.get(b.issue_id, ''))}" for b in plan.blocked)
    lines.extend(
        f"may move: {m.issue_ref} (depends on issues you may not see; dates not shown): "
        f"{one_line(subjects.get(m.issue_id, ''))}"
        for m in plan.may_move
    )
    if plan.hidden_affected:
        lines.append(
            "hidden: issues you may not see follow this one and may have to move; if one would, the apply is "
            "refused (cascade_blocked)."
        )
    lines.extend(_conflict_lines(plan.conflicts_remaining))
    lines.append(f"plan_token: {plan.plan_token}")
    if plan.applicable:
        lines.append(
            "To apply: call specivo_reschedule again with the same issue_ref, dates and mode, dry_run=false and "
            "this plan_token."
        )
    else:
        lines.append(
            "Cannot be applied while anything is blocked (all or nothing). To change only this issue, use "
            "specivo_update_issue with start_date/due_date."
        )
    return lines


def _applied_lines(plan: Plan, subjects: dict[int, str]) -> list[str]:
    lines = [f"Rescheduled {len(plan.moves)} issue(s) (mode {plan.mode}):" if plan.moves else "Nothing to move."]
    lines.extend(f"  {_move_line(m, subjects)}" for m in plan.moves)
    lines.extend(_conflict_lines(plan.conflicts_remaining))
    return lines


def _conflict_lines(conflicts: tuple[ScheduleConflict, ...]) -> list[str]:
    if not conflicts:
        return []
    return ["Conflicts left: " + "; ".join(_conflict_text(c) for c in conflicts)]


def _conflict_text(conflict: ScheduleConflict) -> str:
    return (
        f"{conflict.successor_ref} starts {conflict.start}, before {conflict.earliest_start} "
        f"(follows {conflict.predecessor_ref}, delay {conflict.delay or 0})"
    )


def _move_line(move: PlannedMove, subjects: dict[int, str]) -> str:
    """``ACME-14 2026-12-06..2026-12-10 -> 2026-12-09..2026-12-13 (follows ACME-12, delay 0): subject``."""
    return (
        f"{move.issue_ref} {_span(move.old_start, move.old_due)} -> {_span(move.new_start, move.new_due)} "
        f"({_because(move)}): {one_line(subjects.get(move.issue_id, ''))}"
    )


def _because(move: PlannedMove) -> str:
    if move.because == "follows":
        return f"follows {move.because_ref or 'a preceding issue'}, delay {move.delay or 0}"
    if move.because == "parent":
        return f"with parent {move.because_ref}" if move.because_ref else "with its parent issue"
    return move.because


def _span(start: date | None, due: date | None) -> str:
    return f"{start or _NO_DATE}..{due or _NO_DATE}"
