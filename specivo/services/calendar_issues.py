"""Calendar items of issues: ``issue_due``, ``issue_start`` and ``issue_span``, and the overdue list.

- ``issue_due``: an issue whose due date is one of the window's days;
- ``issue_start``: an issue whose start date is one of them (when due items
  are asked for too, not when it equals the due date: that issue is listed
  once, as due);
- ``issue_span``: an issue with both dates whose range touches the window,
  as one item from start to due (for calendar grids and feeds; the agenda
  leaves it out by default). With ``span_replaces_due`` (the ICS feeds' span
  mode) such an issue has no ``issue_due`` item besides: due items are then
  read only for issues without a start date, or with one after the due date
  (only imported rows: such an issue gets its due item and no span).

Open issues are listed, and closed ones whose dates fall in the window, the
latter without markers. Scope ``me`` and ``user:<login>`` read the person's
assigned issues, ``project:KEY`` every issue of the project. Every filter,
the reader's visibility included, is SQL before the cap, so a hidden issue
is never counted.

:func:`overdue_items` lists the open issues due before the window (and before
today), oldest first, for the agenda's ``Overdue`` block.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import ClassVar

from sqlalchemy import Select, and_, case, func, or_, select
from sqlalchemy.sql.elements import ColumnElement

from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.services.calendar_access import query_readable
from specivo.services.calendar_markers import CLOSED_CATEGORIES, IssueFacts, issue_markers
from specivo.services.calendar_model import (
    ISSUE_DUE,
    ISSUE_SPAN,
    ISSUE_START,
    MAX_ITEMS,
    MAX_OVERDUE,
    CalendarItem,
    CalendarQuery,
    CalendarWindow,
    Marker,
    ResolvedScope,
)
from specivo.services.entity_link_types import issue_ref, issue_url


def _scope_clause(scope: ResolvedScope) -> ColumnElement[bool]:
    if scope.project is not None:
        return Issue.project_id == scope.project.id
    return Issue.assigned_to_id == scope.subject_id


def _span_replaces_due(query: CalendarQuery, kinds: frozenset[str]) -> bool:
    return query.span_replaces_due and ISSUE_SPAN in kinds


def _window_clause(window: CalendarWindow, kinds: frozenset[str], span_replaces_due: bool) -> ColumnElement[bool]:
    first, last = window.first_day, window.last_day
    parts: list[ColumnElement[bool]] = []
    if ISSUE_DUE in kinds:
        due: ColumnElement[bool] = Issue.due_date.between(first, last)
        if span_replaces_due:
            # An issue with a start on or before its due date is read through its span instead.
            due = and_(due, or_(Issue.start_date.is_(None), Issue.start_date > Issue.due_date))
        parts.append(due)
    if ISSUE_START in kinds:
        starts: ColumnElement[bool] = Issue.start_date.between(first, last)
        if ISSUE_DUE in kinds:
            starts = and_(starts, Issue.start_date.is_distinct_from(Issue.due_date))
        parts.append(starts)
    if ISSUE_SPAN in kinds:
        parts.append(_spans(first, last))
    return or_(*parts)


def _spans(first: date, last: date) -> ColumnElement[bool]:
    return and_(Issue.start_date <= last, Issue.due_date >= first)


def _first_listed(window: CalendarWindow, kinds: frozenset[str]) -> ColumnElement[date]:
    """The first day an issue makes an item on, from the asked kinds only (``LEAST`` skips the NULLs)."""
    first, last = window.first_day, window.last_day
    parts: list[ColumnElement[date]] = []
    if ISSUE_DUE in kinds:
        parts.append(case((Issue.due_date.between(first, last), Issue.due_date)))
    if ISSUE_START in kinds:
        parts.append(case((Issue.start_date.between(first, last), Issue.start_date)))
    if ISSUE_SPAN in kinds:
        parts.append(case((_spans(first, last), func.greatest(Issue.start_date, first))))
    return func.least(*parts)


async def _base(query: CalendarQuery) -> Select[Issue, str, bool]:
    closed = IssueStatus.category.in_(CLOSED_CATEGORIES)
    stmt = (
        select(Issue, IssueStatus.name, closed)
        .join(IssueStatus, IssueStatus.id == Issue.status_id)
        .where(_scope_clause(query.scope), await query_readable(query))
    )
    if query.assignee_id is not None:
        stmt = stmt.where(Issue.assigned_to_id == query.assignee_id)
    return stmt.where(IssueStatus.category.not_in(CLOSED_CATEGORIES)) if query.open_only else stmt


def _facts(issue: Issue, closed: bool) -> IssueFacts:
    return IssueFacts(issue.id, issue.start_date, issue.due_date, closed, issue.fixed_version_id, issue.sprint_id)


class IssueItems:
    """The provider of the issue kinds (see the module docstring)."""

    kinds: ClassVar[frozenset[str]] = frozenset({ISSUE_DUE, ISSUE_START, ISSUE_SPAN})

    async def items(self, query: CalendarQuery) -> list[CalendarItem]:
        """The issue items of *query*: at most ``MAX_ITEMS + 1`` issues read, earliest date first."""
        kinds = query.kinds & self.kinds
        if not kinds or query.window.empty:
            return []
        replaces = _span_replaces_due(query, kinds)
        stmt = (
            (await _base(query))
            .where(_window_clause(query.window, kinds, replaces))
            .order_by(_first_listed(query.window, kinds), Issue.id)
            .limit(MAX_ITEMS + 1)
        )
        rows = (await query.session.execute(stmt)).all()
        markers = await issue_markers(
            query.session,
            query.reader,
            [_facts(issue, closed) for issue, _name, closed in rows],
            query.window.today,
            readable=query.scope.readable_for(query.reader),
        )
        out: list[CalendarItem] = []
        for issue, status_name, closed in rows:
            row = _Row(issue, status_name, bool(closed), markers.get(issue.id, ()))
            out.extend(_issue_items(row, query.window, kinds, span_replaces_due=replaces))
        return out


@dataclass(frozen=True, slots=True)
class _Row:
    """One issue as read, with its status name, closed state and markers."""

    issue: Issue
    status_name: str
    closed: bool
    markers: tuple[Marker, ...]

    def item(self, kind: str, start: date, end: date | None = None) -> CalendarItem:
        issue = self.issue
        return CalendarItem(
            kind=kind,
            title=issue.subject,
            url=issue_url(issue.display_key),
            project_key=issue.project_key,
            start=start,
            end=end,
            ref=issue_ref(issue.project_key, issue.sequence_number),
            status=self.status_name,
            closed=self.closed,
            markers=self.markers,
            source_id=issue.id,
            updated_at=issue.updated_at,
            lock_version=issue.lock_version,
        )


def _due_item(row: _Row, window: CalendarWindow, _kinds: frozenset[str]) -> CalendarItem | None:
    due = row.issue.due_date
    return row.item(ISSUE_DUE, due) if due is not None and window.has_day(due) else None


def _start_item(row: _Row, window: CalendarWindow, kinds: frozenset[str]) -> CalendarItem | None:
    start = row.issue.start_date
    # An issue that starts and is due the same day is listed once, as due (when due items are asked for).
    if start is None or (start == row.issue.due_date and ISSUE_DUE in kinds) or not window.has_day(start):
        return None
    return row.item(ISSUE_START, start)


def _span_item(row: _Row, window: CalendarWindow, _kinds: frozenset[str]) -> CalendarItem | None:
    start, due = row.issue.start_date, row.issue.due_date
    if start is None or due is None or not window.overlaps(start, due):
        return None
    return row.item(ISSUE_SPAN, start, due)


#: How each issue kind makes its item of an issue (None: not this issue).
_ITEM_OF: dict[str, Callable[[_Row, CalendarWindow, frozenset[str]], CalendarItem | None]] = {
    ISSUE_DUE: _due_item,
    ISSUE_START: _start_item,
    ISSUE_SPAN: _span_item,
}


def _issue_items(
    row: _Row, window: CalendarWindow, kinds: frozenset[str], *, span_replaces_due: bool = False
) -> list[CalendarItem]:
    made = [_ITEM_OF[kind](row, window, kinds) for kind in (ISSUE_DUE, ISSUE_START, ISSUE_SPAN) if kind in kinds]
    items = [item for item in made if item is not None]
    if not span_replaces_due:
        return items
    # A start after the due date makes no valid span (its end would precede its start): the due item stays.
    items = [item for item in items if item.kind != ISSUE_SPAN or not _inverted(row.issue)]
    if any(item.kind == ISSUE_SPAN for item in items):
        return [item for item in items if item.kind != ISSUE_DUE]
    return items


def _inverted(issue: Issue) -> bool:
    return issue.start_date is not None and issue.due_date is not None and issue.start_date > issue.due_date


async def overdue_items(query: CalendarQuery) -> tuple[list[CalendarItem], bool]:
    """The open issues of the scope due before the window and before today, oldest first; and whether more exist."""
    if ISSUE_DUE not in query.kinds:
        return [], False
    before = min(query.window.today, query.window.first_day)
    stmt = (
        (await _base(query))
        .where(Issue.due_date < before, IssueStatus.category.not_in(CLOSED_CATEGORIES))
        .order_by(Issue.due_date, Issue.id)
        .limit(MAX_OVERDUE + 1)
    )
    rows = (await query.session.execute(stmt)).all()
    more = len(rows) > MAX_OVERDUE
    rows = rows[:MAX_OVERDUE]
    markers = await issue_markers(
        query.session,
        query.reader,
        [_facts(issue, False) for issue, _name, _closed in rows],
        query.window.today,
        readable=query.scope.readable_for(query.reader),
    )
    items = [
        _Row(issue, status_name, False, markers.get(issue.id, ())).item(ISSUE_DUE, issue.due_date)
        for issue, status_name, _closed in rows
        if issue.due_date is not None
    ]
    return items, more
