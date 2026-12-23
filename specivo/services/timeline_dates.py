"""The days of a project timeline: its window and the date conditions that pick its rows.

:class:`Days` is the window as asked (either end None when not asked for);
:func:`window_of` fills a missing end from :func:`span` (the matching open
issues' dates, padded by :data:`WINDOW_PADDING_DAYS`), keeping it within the
years 1900-9000. :func:`overlaps`, :func:`scheduled` and
:func:`nearest_candidates` are written so that each alternative is served by
one of the partial date indexes of ``issues``
(``tests/integration/test_timeline_date_indexes.py`` checks the plans).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, case, func, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.sql_ids import id_in
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.services.calendar_markers import CLOSED_CATEGORIES
from specivo.services.calendar_service import MAX_YEAR, MIN_YEAR

#: Days added before the earliest and after the latest date of a default window.
WINDOW_PADDING_DAYS = 7
#: The first and last day a window may hold.
FIRST_DAY, LAST_DAY = date(MIN_YEAR, 1, 1), date(MAX_YEAR, 12, 30)


@dataclass(frozen=True, slots=True)
class Days:
    """The window as the reader's days: either end None when not asked for."""

    first: date | None
    last: date | None


def first_date() -> ColumnElement[date]:
    return func.coalesce(Issue.start_date, Issue.due_date)


def last_date(today: date) -> ColumnElement[date]:
    """The due date; the start date without one; for an open issue with a start only, today at the earliest."""
    still_open = and_(Issue.due_date.is_(None), IssueStatus.category.not_in(CLOSED_CATEGORIES))
    return case(
        (still_open, func.greatest(Issue.start_date, today)), else_=func.coalesce(Issue.due_date, Issue.start_date)
    )


def overlaps(days: Days, today: date, open_ids: Sequence[int]) -> list[ColumnElement[bool]]:
    """A scheduled issue's dates touch the asked days (an end not asked for does not limit).

    ``first_date() <= last`` and ``last_date(today) >= first``, written out
    so that each alternative is served by one of the partial date indexes (a
    ``coalesce`` or a ``CASE`` over both columns reads every issue of the
    project): a due date from *first* on (``ix_issues_project_due_date``), a
    start from *first* on without a due date (``ix_issues_project_start_date``),
    and, when today is in or after the asked days, an open issue with a start
    and no due date, which runs until today (``ix_issues_project_dated_status``
    by its status, one of *open_ids*: the statuses not in a closed category).
    Only for issues with a date: an open issue with neither would run until
    today under ``last_date`` but matches no alternative here.
    """
    parts: list[ColumnElement[bool]] = []
    if days.last is not None:
        parts.append(or_(Issue.start_date <= days.last, and_(Issue.start_date.is_(None), Issue.due_date <= days.last)))
    if days.first is not None:
        ends: list[ColumnElement[bool]] = [
            Issue.due_date >= days.first,
            and_(Issue.due_date.is_(None), Issue.start_date >= days.first),
        ]
        if today >= days.first:
            ends.append(and_(Issue.due_date.is_(None), Issue.start_date.is_not(None), id_in(Issue.status_id, open_ids)))
        parts.append(or_(*ends))
    return parts


async def open_status_ids(session: AsyncSession) -> list[int]:
    """The statuses an issue is open in (not in a closed category): an open issue's bar runs until today."""
    stmt = select(IssueStatus.id).where(IssueStatus.category.not_in(CLOSED_CATEGORIES))
    return list((await session.execute(stmt)).scalars())


def scheduled() -> ColumnElement[bool]:
    """The issue has a start or a due date (each alternative is one of the partial date indexes' conditions)."""
    return or_(Issue.start_date.is_not(None), Issue.due_date.is_not(None))


def nearest_today(today: date) -> list[ColumnElement[Any]]:
    """The order keeping the rows nearest *today* under the cap: current and future, then past, latest first."""
    past = last_date(today) < today
    return [case((past, 1), else_=0), case((past, last_date(today))).desc().nulls_first(), first_date()]


def nearest_candidates(
    conditions: Sequence[ColumnElement[bool]], today: date, open_ids: Sequence[int], limit: int
) -> Select[tuple[int]]:
    """Bound each date-index walk before applying the timeline's combined order.

    Current and future rows sort by their first date; past rows sort by
    their last date, descending. Each group uses a single date column when
    split by the presence of a start or due date. These arms are disjoint,
    and a row outside its arm's limit cannot reach the combined limit.
    """
    starts = Issue.start_date.is_not(None)
    no_due = Issue.due_date.is_(None)
    current_start = or_(
        Issue.due_date >= today, and_(no_due, or_(Issue.start_date >= today, id_in(Issue.status_id, open_ids)))
    )
    past_start = and_(no_due, Issue.start_date < today, Issue.status_id.not_in(open_ids))
    arms = (
        (and_(starts, current_start), (Issue.start_date.asc(),)),
        (and_(Issue.start_date.is_(None), Issue.due_date >= today), (Issue.due_date.asc(),)),
        (Issue.due_date < today, (Issue.due_date.desc(), first_date().asc())),
        (past_start, (Issue.start_date.desc(),)),
    )
    candidates = union_all(
        *(
            select(Issue.id).where(*conditions, condition).order_by(*order, Issue.id).limit(limit + 1)
            for condition, order in arms
        )
    ).subquery()
    return select(candidates.c.id)


def pad(day: date, days: int) -> date:
    try:
        return day + timedelta(days=days)
    except OverflowError:
        return date.max if days > 0 else date.min


def clamp(day: date) -> date:
    """*day* within the years a window may hold."""
    return min(max(day, FIRST_DAY), LAST_DAY)


def window_of(days: Days, span: tuple[date | None, date | None], today: date) -> tuple[date, date]:
    """The first and last day: as asked, else the *span* of the issues padded by a week, else around *today*."""
    earliest, latest = span
    first = days.first or (pad(earliest, -WINDOW_PADDING_DAYS) if earliest else None)
    last = days.last or (pad(latest, WINDOW_PADDING_DAYS) if latest else None)
    first = clamp(first or min(pad(today, -WINDOW_PADDING_DAYS), last or today))
    return first, clamp(last or max(pad(today, WINDOW_PADDING_DAYS), first))


async def span(
    session: AsyncSession, scheduled: list[ColumnElement[bool]], days: Days, today: date, open_ids: Sequence[int]
) -> tuple[date | None, date | None]:
    """The earliest first and latest last date of the open issues meeting *scheduled* within *days* (else of all).

    Open by status id (*open_ids*), so ``ix_issues_project_dated_status`` reads
    only the project's open dated issues.
    """
    conditions = [*scheduled, *overlaps(days, today, open_ids)]
    open_only = id_in(Issue.status_id, open_ids)
    span: tuple[date | None, date | None] = (None, None)
    for extra in ([open_only], []):
        stmt = (
            select(func.min(first_date()), func.max(last_date(today)))
            .join(IssueStatus, IssueStatus.id == Issue.status_id)
            .where(*conditions, *extra)
        )
        span = tuple((await session.execute(stmt)).one())  # type: ignore[assignment]
        if span[0] is not None:
            break
    return span
