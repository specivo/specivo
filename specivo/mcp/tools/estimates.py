"""Hour estimates and spent hours in the MCP issue tools.

The three estimates are the issue's own columns (``estimated_hours``,
``original_estimate``, ``remaining_estimate``), set by hand. Spent hours are
what the issue page calls "Time logged": people's hours on the issue itself,
from the time entries the reader may read; time entries an agent logged and
measured agent time are not counted. Spent hours are only shown to readers
who hold ``view_time_entries`` in the project, as on the issue page.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import Select, func, not_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.constants import ISSUE_LIST_SUM_CAP
from specivo.core.exceptions import ValidationError
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.time_entry import TimeEntry
from specivo.models.user import User
from specivo.services.permission_service import Permission, check_permission
from specivo.services.time_entry_service import TimeEntryService, agent_logged_clause

#: Largest estimate the columns hold (``Numeric(10, 2)``).
MAX_ESTIMATE_HOURS = 99_999_999

#: MCP parameter name -> issue column.
ESTIMATE_PARAMS: dict[str, str] = {
    "estimated_hours": "estimated_hours",
    "original_estimate_hours": "original_estimate",
    "remaining_estimate_hours": "remaining_estimate",
}

_time_entry_svc = TimeEntryService()


def estimate_fields(values: dict[str, float | None]) -> dict[str, Decimal | None]:
    """The ``IssueCreate`` / ``IssueUpdate`` fields for the estimate parameters a tool call passed.

    *values* maps MCP parameter names to what the caller sent; ``None`` means
    omitted and is left out. ``0`` clears the estimate (a null column).
    Values are rounded to two decimals (0.01 h); a negative, non-finite or
    too large value, or a positive one that rounds to 0, is refused, naming
    the parameter.
    """
    fields: dict[str, Decimal | None] = {}
    for param, value in values.items():
        if value is None:
            continue
        if not math.isfinite(value) or not 0 <= value <= MAX_ESTIMATE_HOURS:
            raise ValidationError(
                f"{param} must be between 0 and {MAX_ESTIMATE_HOURS} hours (0 clears it)", field=param
            )
        hours = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if value > 0 and hours == 0:
            raise ValidationError(f"{param} must be at least 0.01 hours, or 0 to clear it", field=param)
        fields[ESTIMATE_PARAMS[param]] = hours if hours > 0 else None
    return fields


def format_hours(hours: Decimal | float | int) -> str:
    """``4.5h``, ``10h``, ``0h``: hours without trailing zeros."""
    text = f"{Decimal(str(hours)).quantize(Decimal('0.01')):f}".rstrip("0").rstrip(".")
    return f"{text}h"


async def can_see_spent(session: AsyncSession, user: User, project_id: int) -> bool:
    """Whether *user* sees spent hours in the project: ``view_time_entries``, as the issue page's "Time logged"."""
    return await check_permission(user, project_id, Permission.VIEW_TIME_ENTRIES, session)


async def _people_hours_where(session: AsyncSession, user: User, project: Project) -> list[ColumnElement[bool]]:
    """The conditions keeping people's time entries *user* may read in *project*."""
    where: list[ColumnElement[bool]] = [not_(agent_logged_clause())]
    clause = await _time_entry_svc.visible_entries_clause(session, user, project)
    if clause is not None:
        where.append(clause)
    return where


async def spent_by_issue(
    session: AsyncSession, user: User, project: Project, issue_ids: list[int]
) -> dict[int, Decimal]:
    """People's hours on each of *issue_ids* that *user* may read; issues without any are left out. One query."""
    if not issue_ids:
        return {}
    stmt = (
        select(TimeEntry.issue_id, func.sum(TimeEntry.hours))
        .where(TimeEntry.issue_id.in_(issue_ids), *await _people_hours_where(session, user, project))
        .group_by(TimeEntry.issue_id)
    )
    return {int(issue_id): Decimal(str(hours)) for issue_id, hours in (await session.execute(stmt)).all() if issue_id}


@dataclass(frozen=True, slots=True)
class HoursTotals:
    """The estimates and spent hours summed over a listing; ``spent`` is None when the reader may not see it.

    ``summed`` is false when the listing holds more than ``ISSUE_LIST_SUM_CAP``
    issues: nothing was summed and the hours are zeros. ``spent_visible`` says
    whether the reader may see spent hours, summed or not, so the listed issues
    still show their own.
    """

    issues: int
    estimated: Decimal
    original: Decimal
    remaining: Decimal
    spent: Decimal | None
    summed: bool = True
    spent_visible: bool = False

    def line(self) -> str:
        """``Hours (12 issues): estimated 40h, original 36h, remaining 12h, spent 30.5h``."""
        if not self.summed:
            return (
                f"Hours: not summed, more than {ISSUE_LIST_SUM_CAP} issues match; narrow the filters "
                "(status, release, sprint, assignee, tag) for totals."
            )
        parts = [
            f"estimated {format_hours(self.estimated)}",
            f"original {format_hours(self.original)}",
            f"remaining {format_hours(self.remaining)}",
        ]
        if self.spent is not None:
            parts.append(f"spent {format_hours(self.spent)}")
        noun = "issue" if self.issues == 1 else "issues"
        return f"Hours ({self.issues} {noun}): " + ", ".join(parts)


async def listing_totals(session: AsyncSession, user: User, project: Project, issue_ids: Select[Any]) -> HoursTotals:
    """The totals over every issue *issue_ids* selects (a ``select(Issue.id)`` of the whole listing, unpaged).

    Reads at most ``ISSUE_LIST_SUM_CAP`` + 1 issues: a listing with more is
    not summed (``summed`` false) rather than read whole.
    """
    ids = issue_ids.limit(ISSUE_LIST_SUM_CAP + 1).subquery()
    count, estimated, original, remaining = (
        await session.execute(
            select(
                func.count(),
                func.coalesce(func.sum(Issue.estimated_hours), 0),
                func.coalesce(func.sum(Issue.original_estimate), 0),
                func.coalesce(func.sum(Issue.remaining_estimate), 0),
            ).where(Issue.id.in_(select(ids.c.id)))
        )
    ).one()
    visible = await can_see_spent(session, user, project.id)
    if count > ISSUE_LIST_SUM_CAP:
        zero = Decimal(0)
        return HoursTotals(
            issues=count, estimated=zero, original=zero, remaining=zero, spent=None, summed=False, spent_visible=visible
        )
    spent: Decimal | None = None
    if visible:
        stmt = select(func.coalesce(func.sum(TimeEntry.hours), 0)).where(
            TimeEntry.issue_id.in_(select(ids.c.id)), *await _people_hours_where(session, user, project)
        )
        spent = Decimal(str(await session.scalar(stmt)))
    return HoursTotals(
        issues=count,
        estimated=Decimal(str(estimated)),
        original=Decimal(str(original)),
        remaining=Decimal(str(remaining)),
        spent=spent,
        spent_visible=visible,
    )


def issue_hours_text(issue: Issue, spent: Decimal | None) -> str:
    """``est 4h, orig 4h, rem 2h, spent 1.5h`` for one listed issue: the values it has; empty when none.

    *spent* is None when the reader may not see spent hours; zero spent hours are left out.
    """
    parts: list[str] = []
    if issue.estimated_hours:
        parts.append(f"est {format_hours(issue.estimated_hours)}")
    if issue.original_estimate is not None:
        parts.append(f"orig {format_hours(issue.original_estimate)}")
    if issue.remaining_estimate is not None:
        parts.append(f"rem {format_hours(issue.remaining_estimate)}")
    if spent:
        parts.append(f"spent {format_hours(spent)}")
    return ", ".join(parts)


def hours_suffix(issue: Issue, spent: dict[int, Decimal]) -> str:
    """``  [hours: est 4h, spent 1.5h]`` to end a listed issue's line, or empty when it has no hours to show."""
    text = issue_hours_text(issue, spent.get(issue.id))
    return f"  [hours: {text}]" if text else ""
