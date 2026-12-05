"""Calendar items of recurring patterns: ``recurring``, the occurrences not generated yet.

An enabled pattern's future occurrences in the window come from
``RecurringPatternService.upcoming_occurrences`` (skips applied, occurrences
that already have an issue left out: that issue is listed as an issue
instead). Each is an all-day item on the occurrence's date in the pattern's
time zone, titled like the issue it will become (macros expanded).

Which patterns: ``project:KEY`` every enabled pattern of the project;
``me`` and ``user:<login>`` the patterns whose template assigns the person.
Only patterns of projects where the reader holds ``view_issues`` with the
issue tracking module on, and only those the reader would see the issues of
(:func:`~specivo.services.calendar_access.pattern_visible`): a private
pattern stays hidden from a reader who would not see its private issues.

:func:`visible_patterns` is the same selection without the expansion, for a
feed that writes a pattern as one recurring event.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import ClassVar

from sqlalchemy import select

from specivo.core.config import get_settings
from specivo.core.i18n import recipient_timezone
from specivo.models.project import Project
from specivo.models.recurring_pattern import RecurringPattern
from specivo.services.calendar_access import pattern_visible, readable_project_ids
from specivo.services.calendar_model import MAX_ITEMS, RECURRING, CalendarItem, CalendarQuery
from specivo.services.recurrence import expand_macros
from specivo.services.recurring_pattern_service import RecurringPatternService


def pattern_url(project_key: str, pattern_id: int) -> str:
    """The page of a recurring pattern."""
    return f"/projects/{project_key}/recurring-patterns/{pattern_id}/"


async def visible_patterns(query: CalendarQuery) -> list[tuple[RecurringPattern, Project]]:
    """The enabled patterns of *query*'s scope that the reader may see, with their projects, by id."""
    stmt = select(RecurringPattern, Project).join(Project, Project.id == RecurringPattern.project_id)
    stmt = stmt.where(RecurringPattern.enabled.is_(True))
    if query.scope.project is not None:
        stmt = stmt.where(RecurringPattern.project_id == query.scope.project.id)
    else:
        stmt = stmt.where(RecurringPattern.template_assigned_to_id == query.scope.subject_id)
    rows = (await query.session.execute(stmt.order_by(RecurringPattern.id))).tuples().all()
    readable = await readable_project_ids(query.session, query.reader, {project.id for _pattern, project in rows})
    return [
        (pattern, project)
        for pattern, project in rows
        if project.id in readable and await pattern_visible(query.session, query.reader, pattern, project)
    ]


class RecurringItems:
    """The provider of ``recurring`` items (see the module docstring)."""

    kinds: ClassVar[frozenset[str]] = frozenset({RECURRING})

    def __init__(self) -> None:
        self._patterns = RecurringPatternService()

    async def items(self, query: CalendarQuery) -> list[CalendarItem]:
        """The future occurrences of the visible patterns in the window, at most ``MAX_ITEMS + 1``."""
        if RECURRING not in query.kinds or query.window.empty:
            return []
        start = max(query.window.since, query.window.now)
        if start >= query.window.until:
            return []
        out: list[CalendarItem] = []
        for pattern, project in await visible_patterns(query):
            for occurrence in await self._occurrences(query, pattern, start):
                out.append(self._item(query, pattern, project, occurrence))
                if len(out) > MAX_ITEMS:
                    return out
        return out

    async def _occurrences(self, query: CalendarQuery, pattern: RecurringPattern, start: datetime) -> list[datetime]:
        """Occurrences in ``[start, until)``, read in steps of the preview's longest window."""
        step = timedelta(days=get_settings().recurring_tasks_max_lead_time_days)
        found: list[datetime] = []
        cursor = start
        while cursor < query.window.until and len(found) <= MAX_ITEMS:
            end = min(cursor + step, query.window.until)
            chunk = await self._patterns.upcoming_occurrences(
                query.session, pattern, cursor, end, exclude_generated=True
            )
            found += [occ for occ in chunk if cursor <= occ < end]
            cursor = end
        return found

    @staticmethod
    def _item(query: CalendarQuery, pattern: RecurringPattern, project: Project, occurrence: datetime) -> CalendarItem:
        local_date = occurrence.astimezone(recipient_timezone(pattern.timezone)).date()
        title = expand_macros(pattern.template_subject, local_date, query.reader.language or "en")
        return CalendarItem(
            kind=RECURRING,
            title=title or pattern.template_subject,
            url=pattern_url(project.key, pattern.id),
            project_key=project.key,
            start=local_date,
            timezone=pattern.timezone,
            source_id=pattern.id,
            updated_at=pattern.updated_at,
            lock_version=pattern.lock_version,
            occurrence_at=occurrence,
        )
