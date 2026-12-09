"""Read side of recurring patterns: the spec adapter and occurrence previews.

:class:`RecurringOccurrenceReader` holds what every consumer of a pattern's
upcoming occurrences needs (REST, MCP and web previews, and later the calendar,
feeds and meeting series) without touching generation. ``RecurringPatternService``
inherits it, so callers use ``RecurringPatternService.upcoming_occurrences``.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.exceptions import NotFoundError
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.recurrence_exception import RecurrenceException
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.user import User
from specivo.services.occurrence_issues import seen_generated_occurrences
from specivo.services.recurrence import RecurrenceSpec, expand_occurrences

#: How many skipped occurrences the occurrence listings show, newest first.
SKIPPED_LIST_LIMIT = 20


class RecurringOccurrenceReader:
    """Expand a pattern's occurrences with its exceptions applied; no writes.

    Every preview window is capped at ``recurring_tasks_max_lead_time_days``
    from its start, silently: a caller that needs a longer range must page
    through it in capped windows.
    """

    # ------------------------------------------------------------------
    # Spec adapter
    # ------------------------------------------------------------------

    def build_spec(self, pattern: RecurringPattern) -> RecurrenceSpec:
        """Adapt an ORM pattern to the engine's frozen RecurrenceSpec.

        This is the ``from_pattern`` adapter the DB-free engine deliberately
        omitted: it maps ORM column names (``rrule_interval`` / ``rrule_count``)
        onto the spec's ``interval`` / ``count`` and copies the BY* parts.
        """
        return RecurrenceSpec(
            freq=pattern.freq,
            dtstart=pattern.dtstart,
            timezone=pattern.timezone,
            interval=pattern.rrule_interval,
            byday=list(pattern.byday) if pattern.byday else None,
            bymonthday=list(pattern.bymonthday) if pattern.bymonthday else None,
            bymonth=list(pattern.bymonth) if pattern.bymonth else None,
            bysetpos=list(pattern.bysetpos) if pattern.bysetpos else None,
            count=pattern.rrule_count,
            until=pattern.until,
            working_day_adjustment=pattern.working_day_adjustment,
            working_days=list(pattern.working_days),
            holiday_calendar=list(pattern.holiday_calendar) if pattern.holiday_calendar else None,
            rrule_raw=pattern.rrule_raw,
        )

    # ------------------------------------------------------------------
    # Occurrence preview
    # ------------------------------------------------------------------

    @staticmethod
    def preview_window_days(pattern: RecurringPattern, days: int | None = None) -> int:
        """Look-ahead days for a preview: *days* or the pattern's lead time, capped.

        The cap is ``recurring_tasks_max_lead_time_days``, so no preview expands
        an unbounded series.
        """
        window_days = days if days is not None else pattern.creation_lead_time_days
        return min(window_days, get_settings().recurring_tasks_max_lead_time_days)

    async def upcoming_occurrences(
        self,
        session: AsyncSession,
        pattern: RecurringPattern,
        start: datetime,
        end: datetime,
        *,
        exclude_generated_for: User | None = None,
    ) -> list[datetime]:
        """Occurrences of *pattern* in ``[start, end]`` without creating issues.

        Returns sorted, tz-aware UTC instants. Skip exceptions are applied as
        EXDATEs, so the preview matches what generation would produce. *end* is
        capped at ``start + recurring_tasks_max_lead_time_days``; a window that
        ends before it starts is empty. With *exclude_generated_for* (a
        reader), occurrences whose generated issue that reader may see are
        left out; one generated but hidden from them stays, as if not
        generated yet (``occurrence_issues``), so the preview reveals no
        hidden issue.
        """
        end = min(end, start + timedelta(days=get_settings().recurring_tasks_max_lead_time_days))
        if end < start:
            return []
        exdates, _overrides = await self._load_exceptions(session, pattern.id)
        occurrences = expand_occurrences(self.build_spec(pattern), start, end, exdates)
        if exclude_generated_for is not None and occurrences:
            project = await session.get(Project, pattern.project_id)
            if project is None:
                raise NotFoundError(f"Project {pattern.project_id} not found")
            generated = await seen_generated_occurrences(session, exclude_generated_for, pattern, project)
            occurrences = [occ for occ in occurrences if occ not in generated]
        return occurrences

    @staticmethod
    async def skipped_occurrences(
        session: AsyncSession, pattern: RecurringPattern, limit: int = SKIPPED_LIST_LIMIT
    ) -> list[RecurrenceException]:
        """The newest *limit* skips of *pattern* (by occurrence), with why the generator skipped any itself.

        A skip a person or agent saved has no ``reason``; one the generator
        recorded carries the refusal code and, for ``on_behalf_of_not_permitted``,
        the ``missing_permission``.
        """
        result = await session.execute(
            select(RecurrenceException)
            .where(RecurrenceException.recurring_pattern_id == pattern.id, RecurrenceException.kind == "skip")
            .order_by(RecurrenceException.occurrence_at.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Exception and instance lookups
    # ------------------------------------------------------------------

    async def _load_exceptions(
        self, session: AsyncSession, pattern_id: int
    ) -> tuple[set[datetime], dict[datetime, RecurrenceException]]:
        """Return (skip EXDATE set, {occurrence_at: override exception})."""
        result = await session.execute(
            select(RecurrenceException).where(RecurrenceException.recurring_pattern_id == pattern_id)
        )
        exdates: set[datetime] = set()
        overrides: dict[datetime, RecurrenceException] = {}
        for exc in result.scalars().all():
            if exc.kind == "skip":
                exdates.add(exc.occurrence_at)
            elif exc.kind == "override":
                overrides[exc.occurrence_at] = exc
        return exdates, overrides

    async def _existing_occurrences(self, session: AsyncSession, pattern_id: int) -> set[datetime]:
        """Set of occurrence instants that already have a materialised issue."""
        result = await session.execute(
            select(Issue.original_occurrence_at).where(
                Issue.recurring_pattern_id == pattern_id,
                Issue.original_occurrence_at.is_not(None),
            )
        )
        return {row for row in result.scalars().all() if row is not None}
