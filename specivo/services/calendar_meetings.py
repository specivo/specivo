"""Calendar items of meetings: ``meeting``, single meetings and the occurrences of meeting series.

Two sources make the items, both timed (aware instants and the zone the
meeting was planned in):

- **meetings** (rows of ``meetings``) that overlap the window and are not
  cancelled, at their own time;
- **virtual occurrences** of the enabled series: the rule expanded with the
  shared engine (``meeting_series_rule.expand``), each at the rule's time
  and as long as the series' meetings. An occurrence that has a meeting row
  (``series_id``, ``occurrence_at``), whoever may open it and whatever its
  status, is not listed as an occurrence: the meeting is listed instead when
  the reader may open it and it is not cancelled. So an occurrence is never
  listed twice, a cancelled one never, and one moved elsewhere only at its
  new time.

**Who sees what.** Meetings and series are read by one rule (``meeting_visibility``:
the module on, the ``view_meetings`` permission, restricted ones only for their
participants and author, an agent only what its person may open too). Both
predicates come from one lookup of the reader's rights
(``visible_clauses_for``, via :func:`scope_clauses`). Hidden rows are filtered in
SQL, before any limit, so they are never counted.

**Scopes.** ``project:KEY``: every meeting and series of the project the
reader may open (narrowed to one person's by ``assignee``: those they take
part in). ``me`` and ``user:<login>``: the meetings and series the person
takes part in as a user participant, among those the reader may open.

:func:`scope_meetings`, :func:`scope_series` and :func:`taken_occurrences`
are also what the ICS feed reads (:mod:`specivo.services.ics_meetings`), so
the calendar, the agenda and the feeds agree.
"""

from __future__ import annotations

import heapq
import itertools
import logging
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, ClassVar
from zoneinfo import ZoneInfoNotFoundError

from sqlalchemy import String, cast, exists, func, or_, select
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from specivo.models.meeting import STATUS_CANCELLED, VISIBILITY_PARTICIPANTS, Meeting, MeetingParticipant
from specivo.models.meeting_series import MeetingSeries, MeetingSeriesParticipant
from specivo.models.project import Project
from specivo.services import meeting_series_rule
from specivo.services.calendar_model import MEETING, CalendarItem, CalendarQuery, CalendarWindow
from specivo.services.entity_link_types import meeting_ref, meeting_url
from specivo.services.meeting_series_access import SERIES
from specivo.services.meeting_visibility import MEETINGS, visible_clauses_for

logger = logging.getLogger(__name__)


def series_url(project_key: str, series_id: int, occurrence_at: datetime | None = None) -> str:
    """The page of a meeting series; with *occurrence_at*, showing that occurrence's agenda."""
    path = f"/projects/{project_key}/meeting-series/{series_id}/"
    if occurrence_at is None:
        return path
    return f"{path}?agenda={occurrence_at.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}"


def _person_id(query: CalendarQuery) -> int | None:
    """The person whose meetings a read keeps: the scope's person, or the assignee filter of a project read."""
    if query.scope.project is None:
        return query.scope.subject_id
    return query.assignee_id


def _own_restricted(
    query: CalendarQuery, visibility: Any, author_id: Any, takes_part: Callable[[int], ColumnElement[bool]]
) -> ColumnElement[bool] | None:
    """For a read that leaves the instance (a feed): restricted rows only when the reader takes part or wrote them.

    Administrators open every restricted meeting, but a feed URL is handed to another calendar service; there
    an administrator's feed carries only the restricted meetings they are in, like anyone's.
    """
    if not query.own_restricted_only:
        return None
    reader = query.reader.id
    return or_(visibility != VISIBILITY_PARTICIPANTS, author_id.is_not_distinct_from(reader), takes_part(reader))


def _takes_part(user_id: int) -> ColumnElement[bool]:
    mine = aliased(MeetingParticipant)
    return exists(select(mine.id).where(mine.meeting_id == Meeting.id, mine.user_id == user_id))


def _takes_part_in_series(user_id: int) -> ColumnElement[bool]:
    mine = aliased(MeetingSeriesParticipant)
    return exists(select(mine.id).where(mine.series_id == MeetingSeries.id, mine.user_id == user_id))


@dataclass(frozen=True, slots=True)
class ScopeClauses:
    """The reader's visibility predicates over ``meetings`` and ``meeting_series``, built from one lookup."""

    meetings: ColumnElement[bool]
    series: ColumnElement[bool]


async def scope_clauses(query: CalendarQuery) -> ScopeClauses:
    """The reader's two visibility predicates, from one lookup of their projects and of an agent's person.

    Built for ``query.reader`` alone: pass them to :func:`scope_meetings` and :func:`scope_series` of the same
    query, never to another reader's.
    """
    meetings, series = await visible_clauses_for(query.session, query.reader, (MEETINGS, SERIES))
    return ScopeClauses(meetings, series)


async def scope_meetings(
    query: CalendarQuery, start: datetime, end: datetime, clauses: ScopeClauses | None = None
) -> list[tuple[Meeting, str]]:
    """The meetings of *query*'s scope the reader may open that overlap ``[start, end)``, not cancelled.

    With their project keys, earliest first, at most ``query.limit + 1``. A
    meeting without an end counts as an instant. *clauses* are the reader's
    (:func:`scope_clauses`) when the caller built them already.
    """
    clauses = clauses or await scope_clauses(query)
    stmt = (
        select(Meeting, Project.key)
        .join(Project, Project.id == Meeting.project_id)
        .where(
            clauses.meetings,
            Meeting.status != STATUS_CANCELLED,
            Meeting.starts_at < end,
            func.coalesce(Meeting.ends_at, Meeting.starts_at) >= start,
        )
    )
    if query.scope.project is not None:
        stmt = stmt.where(Meeting.project_id == query.scope.project.id)
    person = _person_id(query)
    if person is not None:
        stmt = stmt.where(_takes_part(person))
    own = _own_restricted(query, Meeting.visibility, Meeting.author_id, _takes_part)
    if own is not None:
        stmt = stmt.where(own)
    # The service's tie order (project, ref, title, id), byte-wise as Python compares text, so the cut is exact.
    stmt = stmt.order_by(
        Meeting.starts_at,
        Project.key.collate("C"),
        cast(Meeting.number, String).collate("C"),
        Meeting.title.collate("C"),
        Meeting.id,
    ).limit(query.limit + 1)
    return [(meeting, key) for meeting, key in (await query.session.execute(stmt)).all()]


async def scope_series(query: CalendarQuery, clauses: ScopeClauses | None = None) -> list[tuple[MeetingSeries, str]]:
    """The enabled series of *query*'s scope the reader may open, with their project keys, by id.

    *clauses* are the reader's (:func:`scope_clauses`) when the caller built them already.
    """
    clauses = clauses or await scope_clauses(query)
    stmt = (
        select(MeetingSeries, Project.key)
        .join(Project, Project.id == MeetingSeries.project_id)
        .where(MeetingSeries.enabled.is_(True), clauses.series)
    )
    if query.scope.project is not None:
        stmt = stmt.where(MeetingSeries.project_id == query.scope.project.id)
    person = _person_id(query)
    if person is not None:
        stmt = stmt.where(_takes_part_in_series(person))
    own = _own_restricted(query, MeetingSeries.visibility, MeetingSeries.author_id, _takes_part_in_series)
    if own is not None:
        stmt = stmt.where(own)
    return [(series, key) for series, key in (await query.session.execute(stmt.order_by(MeetingSeries.id))).all()]


@dataclass(frozen=True, slots=True)
class Taken:
    """A meeting row that holds an occurrence: its id and its last change (for a feed's sequence), nothing more."""

    meeting_id: int
    lock_version: int
    updated_at: datetime | None


async def taken_occurrences(
    query: CalendarQuery, series_ids: list[int], start: datetime, end: datetime | None
) -> dict[int, dict[datetime, Taken]]:
    """The occurrences from *start* (to *end*, inclusive, when given) that have a meeting row, by series.

    Every row counts, also one the reader may not open or a cancelled one:
    such an occurrence is no longer virtual. Only ids and versions leave
    this function, never a meeting's content.
    """
    if not series_ids:
        return {}
    stmt = select(Meeting.series_id, Meeting.occurrence_at, Meeting.id, Meeting.lock_version, Meeting.updated_at)
    stmt = stmt.where(Meeting.series_id.in_(series_ids), Meeting.occurrence_at >= start)
    if end is not None:
        stmt = stmt.where(Meeting.occurrence_at <= end)
    out: dict[int, dict[datetime, Taken]] = defaultdict(dict)
    for series_id, at, meeting_id, lock_version, updated_at in (await query.session.execute(stmt)).all():
        if series_id is not None and at is not None:
            out[series_id][at.astimezone(UTC)] = Taken(meeting_id, lock_version, updated_at)
    return out


def occurrences(series: MeetingSeries, start: datetime, end: datetime) -> list[datetime]:
    """The rule's occurrences of *series* in ``[start, end]`` (UTC); none for a rule the engine refuses."""
    try:
        return meeting_series_rule.expand(series, start, end)
    except ValueError, ZoneInfoNotFoundError:
        # A stored rule that no longer expands shows nothing rather than breaking every calendar of the reader.
        logger.warning("Calendar: meeting series %s has a rule that cannot be expanded", series.id)
        return []


def meeting_item(meeting: Meeting, project_key: str) -> CalendarItem:
    """A meeting the reader may open, at its own time."""
    return CalendarItem(
        kind=MEETING,
        title=meeting.title,
        url=meeting_url(project_key, meeting.number),
        project_key=project_key,
        start=meeting.starts_at.astimezone(UTC),
        end=meeting.ends_at.astimezone(UTC) if meeting.ends_at is not None else None,
        all_day=False,
        timezone=meeting.timezone,
        ref=meeting_ref(project_key, meeting.number),
        source_id=meeting.id,
        updated_at=meeting.updated_at,
        lock_version=meeting.lock_version,
        occurrence_at=meeting.occurrence_at.astimezone(UTC) if meeting.occurrence_at is not None else None,
    )


def occurrence_item(series: MeetingSeries, project_key: str, at: datetime) -> CalendarItem:
    """An occurrence of *series* that has no meeting yet, at the rule's time; it links to the series page."""
    return CalendarItem(
        kind=MEETING,
        title=series.title,
        url=series_url(project_key, series.id, at),
        project_key=project_key,
        start=at,
        end=at + timedelta(minutes=series.duration_minutes),
        all_day=False,
        timezone=series.timezone,
        source_id=series.id,
        updated_at=series.updated_at,
        lock_version=series.lock_version,
        occurrence_at=at,
        series_id=series.id,
    )


class MeetingItems:
    """The provider of ``meeting`` items (see the module docstring)."""

    kinds: ClassVar[frozenset[str]] = frozenset({MEETING})

    async def items(self, query: CalendarQuery) -> list[CalendarItem]:
        """The earliest ``query.limit + 1`` meetings and virtual occurrences that overlap the window."""
        window = query.window
        if MEETING not in query.kinds or window.empty:
            return []
        clauses = await scope_clauses(query)
        found = [
            meeting_item(meeting, key)
            for meeting, key in await scope_meetings(query, window.since, window.until, clauses)
        ]
        found += await self._virtual(query, clauses)
        return heapq.nsmallest(query.limit + 1, found, key=_order)

    @staticmethod
    async def _virtual(query: CalendarQuery, clauses: ScopeClauses) -> list[CalendarItem]:
        """The virtual occurrences, each series cut after ``query.limit + 1`` items built.

        A series yields its occurrences in date order, so its first ``limit + 1`` hold every one of its that
        can be among the earliest ``limit + 1`` of the merged answer: the merge stays exact, and a crowded
        window builds at most ``limit + 1`` items per series. (The rule engine still lists a series' instants
        for the window, at most a few hundred datetimes; only the items are bounded.)
        """
        series_rows = await scope_series(query, clauses)
        if not series_rows:
            return []
        window = query.window
        longest = timedelta(minutes=max(series.duration_minutes for series, _key in series_rows))
        start, end = window.since - longest, window.until
        taken = await taken_occurrences(query, [series.id for series, _key in series_rows], start, end)
        out: list[CalendarItem] = []
        for series, key in series_rows:
            out += itertools.islice(
                _series_items(series, key, start, end, window, taken.get(series.id, {})), query.limit + 1
            )
        return out


def _order(item: CalendarItem) -> tuple[date | datetime, str, str, str, int]:
    """The service's order for items that start together (``calendar_service._sort_key``), so a cut is exact."""
    return item.start, item.project_key, item.display_ref or "", item.title, item.source_id or 0


def _series_items(
    series: MeetingSeries,
    key: str,
    start: datetime,
    end: datetime,
    window: CalendarWindow,
    held: dict[datetime, Taken],
) -> Iterator[CalendarItem]:
    """The items of *series*' occurrences in the window, earliest first, built one at a time."""
    duration = timedelta(minutes=series.duration_minutes)
    for at in occurrences(series, start, end):
        if at not in held and at < window.until and at + duration > window.since:
            yield occurrence_item(series, key, at)
