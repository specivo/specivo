"""Calendar items of recurring patterns: ``recurring``, the occurrences not generated yet.

An enabled pattern's future occurrences are expanded with its skips applied;
occurrences that already have an issue the reader may see are left out (that
issue is listed as an issue instead); one whose issue is hidden from them is
listed as not generated yet, so the calendar shows no hint of it. Each is an
all-day item on the occurrence's date in the pattern's time zone, titled like
the issue it will become (macros expanded), with the pattern's ref
(``pattern:ACME/3``), and is listed when that date is one of the window's days and the occurrence
is not past.

Which patterns: ``project:KEY`` every enabled pattern of the project;
``me`` and ``user:<login>`` the patterns whose template assigns the person.
Only patterns of projects where the reader holds ``view_issues`` with the
issue tracking module on, and only those the reader would see the issues of
(:func:`~specivo.services.pattern_visibility.visible_in_projects_clause`, the
rule of the pattern list and pages): a private pattern stays hidden from a
reader who would not see its private issues, and an agent acting for a
person sees only what both may see.

The cost is a fixed number of queries whatever the number of patterns: the
skips and the generated occurrences of every visible pattern are read at once,
and the expansion itself needs no database (the finest frequency is daily and a
window is at most a year, so a pattern yields a few hundred occurrences at most).

:func:`visible_patterns` is the same selection without the expansion, for a
feed that writes a pattern as one recurring event; :func:`pattern_skips` and
:func:`generated_occurrences` are the exceptions it needs.
"""

from __future__ import annotations

import heapq
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import ClassVar

from sqlalchemy import select
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.i18n import recipient_timezone
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.recurrence_exception import RecurrenceException
from specivo.models.recurring_pattern import RecurringPattern
from specivo.services.calendar_access import ISSUE_MODULE
from specivo.services.calendar_model import MAX_ITEMS, RECURRING, CalendarItem, CalendarQuery, CalendarWindow
from specivo.services.occurrence_issues import everywhere_clause
from specivo.services.pattern_visibility import visible_in_projects_clause
from specivo.services.permission_service import Permission, projects_granting
from specivo.services.plan_refs import pattern_ref
from specivo.services.recurrence import expand_macros, expand_occurrences
from specivo.services.recurring_pattern_service import RecurringPatternService

#: How far past the window the expansion reaches, so a pattern zone ahead of or behind the reader loses no day.
_ZONE_SLACK = timedelta(days=1)


def pattern_url(project_key: str, pattern_id: int) -> str:
    """The page of a recurring pattern."""
    return f"/projects/{project_key}/recurring-patterns/{pattern_id}/"


async def visible_patterns(query: CalendarQuery) -> list[tuple[RecurringPattern, Project]]:
    """The enabled patterns of *query*'s scope that the reader may see, with their projects, by id.

    The projects come first (those holding a pattern of the scope where the
    reader reads issues), then the patterns filtered in SQL by each project's
    read rule (``pattern_visibility.visible_in_projects_clause``), the same rule
    as the pattern list and pages.
    """
    scope: list[ColumnElement[bool]] = [RecurringPattern.enabled.is_(True)]
    if query.scope.project is not None:
        scope.append(RecurringPattern.project_id == query.scope.project.id)
    else:
        scope.append(RecurringPattern.template_assigned_to_id == query.scope.subject_id)
    if query.assignee_id is not None:
        scope.append(RecurringPattern.template_assigned_to_id == query.assignee_id)
    holding = select(RecurringPattern.project_id).where(*scope)
    candidates = list((await query.session.scalars(select(Project).where(Project.id.in_(holding)))).all())
    readable = await projects_granting(
        query.session, query.reader, candidates, Permission.VIEW_ISSUES, module=ISSUE_MODULE
    )
    projects = [project for project in candidates if project.id in readable]
    if not projects:
        return []
    visible = await visible_in_projects_clause(query.session, query.reader, projects)
    stmt = (
        select(RecurringPattern, Project)
        .join(Project, Project.id == RecurringPattern.project_id)
        .where(*scope, visible)
        .order_by(RecurringPattern.id)
    )
    return list((await query.session.execute(stmt)).tuples().all())


async def pattern_skips(query: CalendarQuery, pattern_ids: list[int]) -> dict[int, set[datetime]]:
    """The skipped occurrences of each pattern in *pattern_ids*, by pattern id."""
    rows = await query.session.execute(
        select(RecurrenceException.recurring_pattern_id, RecurrenceException.occurrence_at).where(
            RecurrenceException.recurring_pattern_id.in_(pattern_ids), RecurrenceException.kind == "skip"
        )
    )
    out: dict[int, set[datetime]] = defaultdict(set)
    for pattern_id, occurrence in rows.tuples():
        out[pattern_id].add(occurrence)
    return out


async def generated_occurrences(
    query: CalendarQuery, patterns: list[tuple[RecurringPattern, Project]], start: datetime, end: datetime
) -> dict[int, set[datetime]]:
    """The occurrences in ``[start, end]`` whose issue the reader may see, by pattern id.

    An occurrence whose issue is hidden from the reader (or from an agent's
    person) counts as not generated yet (``occurrence_issues``): it leaves no
    gap and no ``EXDATE`` that would tell a hidden issue is there. A moved
    issue is judged where it is now.
    """
    rows = await query.session.execute(
        select(Issue.recurring_pattern_id, Issue.original_occurrence_at).where(
            Issue.recurring_pattern_id.in_([pattern.id for pattern, _project in patterns]),
            Issue.original_occurrence_at.between(start, end),
            await everywhere_clause(query.session, query.reader),
        )
    )
    out: dict[int, set[datetime]] = defaultdict(set)
    for pattern_id, occurrence in rows.tuples():
        if pattern_id is not None and occurrence is not None:
            out[pattern_id].add(occurrence)
    return out


class RecurringItems:
    """The provider of ``recurring`` items (see the module docstring)."""

    kinds: ClassVar[frozenset[str]] = frozenset({RECURRING})

    def __init__(self) -> None:
        self._patterns = RecurringPatternService()

    async def items(self, query: CalendarQuery) -> list[CalendarItem]:
        """The earliest ``MAX_ITEMS + 1`` future occurrences of the visible patterns on the window's days."""
        window = query.window
        if RECURRING not in query.kinds or window.empty or window.now >= window.until + _ZONE_SLACK:
            return []
        patterns = await visible_patterns(query)
        if not patterns:
            return []
        start = max(window.since - _ZONE_SLACK, window.now)
        end = window.until + _ZONE_SLACK
        ids = [pattern.id for pattern, _project in patterns]
        skips = await pattern_skips(query, ids)
        generated = await generated_occurrences(query, patterns, start, end)
        found = [
            (day, occurrence, pattern.id, pattern, project)
            for pattern, project in patterns
            for day, occurrence in self._days(
                pattern, window, start, end, skips.get(pattern.id, set()), generated.get(pattern.id, set())
            )
        ]
        earliest = heapq.nsmallest(MAX_ITEMS + 1, found, key=lambda row: (row[0], row[1], row[2]))
        return [
            self._item(query, pattern, project, occurrence, day) for day, occurrence, _id, pattern, project in earliest
        ]

    def _days(
        self,
        pattern: RecurringPattern,
        window: CalendarWindow,
        start: datetime,
        end: datetime,
        skips: set[datetime],
        taken: set[datetime],
    ) -> list[tuple[date, datetime]]:
        """*pattern*'s occurrences in ``[start, end]`` not skipped nor generated, on the window's days in its zone."""
        zone = recipient_timezone(pattern.timezone)
        out: list[tuple[date, datetime]] = []
        for occurrence in expand_occurrences(self._patterns.build_spec(pattern), start, end, skips):
            day = occurrence.astimezone(zone).date()
            if occurrence not in taken and window.has_day(day):
                out.append((day, occurrence))
        return out

    @staticmethod
    def _item(
        query: CalendarQuery, pattern: RecurringPattern, project: Project, occurrence: datetime, local_date: date
    ) -> CalendarItem:
        title = expand_macros(pattern.template_subject, local_date, query.reader.language or "en")
        return CalendarItem(
            kind=RECURRING,
            title=title or pattern.template_subject,
            url=pattern_url(project.key, pattern.id),
            ref=pattern_ref(project.key, pattern.id),
            project_key=project.key,
            start=local_date,
            timezone=pattern.timezone,
            source_id=pattern.id,
            updated_at=pattern.updated_at,
            lock_version=pattern.lock_version,
            occurrence_at=occurrence,
        )
