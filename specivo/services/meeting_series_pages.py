"""What the meeting series web pages read: the list, one series with its occurrences and agenda, a meeting's place.

The pages (``specivo.web.pages.meeting_series``) check the module, the
permission and the series the way the REST routes do
(``meeting_series_access.get_for_reader``); this module only reads, for a
reader already allowed in, through the services the REST routes use, so a
page never shows what the API would hide:

- **Occurrences** come from ``MeetingSeriesService.occurrences``: a meeting
  the reader may not open is listed only as a taken occurrence, without its
  number or status.
- **The agenda** comes from ``MeetingAgendaService.build`` for the next
  occurrence that is not cancelled, or for the occurrence asked for.
- **Past meetings** go through ``MeetingService.list_for_reader`` with the
  series filter, so a meeting the reader may not open is neither listed nor
  counted.
- **Meetings off the rule** (``meeting_series_off_rule``): the prepared
  future meetings the reader may open whose time the current rule no longer
  has, for the page's notice.
- **A meeting's place in its series** (previous and next meeting) is read
  only when the reader may open the series, and among the meetings they may
  open.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.core.constants import MAX_DB_INT
from specivo.core.exceptions import AppError
from specivo.models.meeting_series import MeetingSeries
from specivo.schemas.meeting_series import DEFAULT_WINDOW_DAYS, MAX_WINDOW_DAYS
from specivo.services.meeting_pages import ONE_MICROSECOND
from specivo.services.meeting_series_access import visible_series_clause
from specivo.services.meeting_series_agenda import MeetingAgendaService
from specivo.services.meeting_series_memory import Remembered, remembered
from specivo.services.meeting_series_off_rule import off_rule_meetings
from specivo.services.meeting_series_service import MeetingSeriesService
from specivo.services.meeting_service import MeetingFilters, MeetingService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.schemas.meeting_series import AgendaOut, MeetingSeriesOut, OccurrenceOut

#: Occurrences the series page lists from now on.
UPCOMING_OCCURRENCES = 8
#: Past meetings the series page lists, the latest first.
PAST_MEETINGS = 20
#: Series the list page shows on one page.
_series = MeetingSeriesService()
_agenda = MeetingAgendaService()
_meetings = MeetingService()


@dataclass(frozen=True, slots=True)
class SeriesPage:
    """Everything the series page shows."""

    out: MeetingSeriesOut
    occurrences: list[OccurrenceOut]
    agenda: AgendaOut | None
    past: list[Meeting]
    past_total: int
    speakers: list[Remembered]
    #: The agenda asked for is not an occurrence (a stale link): the next occurrence's is shown instead.
    agenda_missed: bool = False
    #: Prepared future meetings the reader may open that the current rule no longer has, by start.
    off_rule: tuple[Meeting, ...] = ()


@dataclass(frozen=True, slots=True)
class SeriesPlace:
    """A meeting's series as its page shows it: the series, and the previous and next meeting the reader may open."""

    series: MeetingSeries
    previous: Meeting | None
    next: Meeting | None


class MeetingSeriesPageService:
    """See the module docstring."""

    async def find(self, session: AsyncSession, project: Project, reader: User, raw_id: str) -> MeetingSeries | None:
        """The series of *project* whose id is *raw_id* (as a filter posts it) if *reader* may open it; else None."""
        raw_id = raw_id.strip()
        if not raw_id.isdecimal() or len(raw_id) > 10 or int(raw_id) > MAX_DB_INT:
            return None
        return await session.scalar(
            select(MeetingSeries).where(
                MeetingSeries.id == int(raw_id),
                MeetingSeries.project_id == project.id,
                await visible_series_clause(session, reader),
            )
        )

    async def list_page(
        self, session: AsyncSession, project: Project, reader: User, now: datetime, offset: int, limit: int
    ) -> tuple[list[MeetingSeriesOut], int]:
        """A page of the series *reader* may open, by name, with their next occurrence; and how many there are."""
        rows, total = await _series.list_for_reader(session, project, reader, offset, limit)
        return await _series.to_out(session, project, rows, reader, now), total

    async def upcoming(
        self, session: AsyncSession, series: MeetingSeries, reader: User, now: datetime
    ) -> list[OccurrenceOut]:
        """The next occurrences from *now* (materialised ones at their own time), at most :data:`UPCOMING_OCCURRENCES`.

        The window grows from 90 days to a year, so a monthly or yearly series still lists some.
        """
        found: list[OccurrenceOut] = []
        for days in (DEFAULT_WINDOW_DAYS, MAX_WINDOW_DAYS):
            found = await _series.occurrences(session, series, now, now + timedelta(days=days), reader)
            if len(found) >= UPCOMING_OCCURRENCES:
                break
        return found[:UPCOMING_OCCURRENCES]

    async def page(
        self,
        session: AsyncSession,
        project: Project,
        series: MeetingSeries,
        reader: User,
        now: datetime,
        agenda_at: datetime | None = None,
    ) -> SeriesPage:
        """The series page of *series*, which *reader* may open; the agenda is of *agenda_at* or the next occurrence.

        An *agenda_at* that is not an occurrence of the series (an old link, a moved rule) falls back to
        the next occurrence, with ``agenda_missed`` set so the page can say so.
        """
        off_rule = await off_rule_meetings(session, [series], reader, now)
        out = (await _series.to_out(session, project, [series], reader, now, off_rule))[0]
        missed = False
        try:
            agenda = await self.agenda(session, project, series, reader, now, agenda_at)
        except AppError as exc:
            if exc.code != "not_an_occurrence":
                raise
            missed = True
            agenda = await self.agenda(session, project, series, reader, now)
        past, past_total = await _meetings.list_for_reader(
            session,
            project,
            reader,
            MeetingFilters(series_id=series.id, date_to=now - ONE_MICROSECOND),
            0,
            PAST_MEETINGS,
        )
        return SeriesPage(
            out=out,
            occurrences=await self.upcoming(session, series, reader, now),
            agenda=agenda,
            past=past,
            past_total=past_total,
            speakers=await remembered(session, series, reader),
            agenda_missed=missed,
            off_rule=tuple(off_rule.get(series.id, [])),
        )

    async def agenda(
        self,
        session: AsyncSession,
        project: Project,
        series: MeetingSeries,
        reader: User,
        now: datetime,
        occurrence_at: datetime | None = None,
    ) -> AgendaOut | None:
        """The agenda of *occurrence_at*, else of the next occurrence not cancelled; None when there is none."""
        target = await _series.agenda_for_occurrence(session, series, occurrence_at, reader, now)
        if target.occurrence_at is None:
            return None
        return await _agenda.build(session, project, target, reader)

    async def place(
        self, session: AsyncSession, project: Project, meeting: Meeting, reader: User
    ) -> SeriesPlace | None:
        """*meeting*'s series with its neighbours, when it has one *reader* may open; else None."""
        if meeting.series_id is None:
            return None
        series = await session.scalar(
            select(MeetingSeries).where(
                MeetingSeries.id == meeting.series_id, await visible_series_clause(session, reader)
            )
        )
        if series is None:
            return None
        before, _total = await _meetings.list_for_reader(
            session,
            project,
            reader,
            MeetingFilters(series_id=series.id, date_to=meeting.starts_at - ONE_MICROSECOND),
            0,
            1,
        )
        after, _total = await _meetings.list_for_reader(
            session,
            project,
            reader,
            MeetingFilters(series_id=series.id, date_from=meeting.starts_at + ONE_MICROSECOND, ascending=True),
            0,
            1,
        )
        return SeriesPlace(series, before[0] if before else None, after[0] if after else None)

    async def meeting_agenda(
        self, session: AsyncSession, project: Project, meeting: Meeting, reader: User
    ) -> AgendaOut:
        """The agenda of *meeting* (which *reader* may open); the series' parts only when they open the series."""
        target = await _series.agenda_for_meeting(session, meeting, reader)
        return await _agenda.build(session, project, target, reader)
