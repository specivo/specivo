"""Meetings in an ICS feed: single meetings, and each meeting series as one recurring event.

The meetings and series are those the calendar lists for the feed's scope
and owner (:mod:`specivo.services.calendar_meetings`), read as the owner:

- **a meeting** is one event ``meeting-<id>@<host>`` with ``DTSTART`` and
  ``DTEND`` in UTC, ``LOCATION`` and ``URL``; cancelled meetings are left out;
- **a series** is one event ``meeting-series-<id>@<host>`` with
  ``DTSTART;TZID=<zone>`` at its first occurrence in the feed's window,
  ``RRULE`` from its rule (:func:`~specivo.services.ics_rrule.export_rule`,
  the same mapping as recurring patterns, ``UNTIL`` in UTC), and the zone's
  ``VTIMEZONE`` (added for every zone the feed uses). An occurrence that has
  a meeting row is written as follows:

  - cancelled, one the owner may not open, or (scope ``me``) one they do
    not take part in: an ``EXDATE``;
  - one whose time, end, title or location differs from the series': an
    override event with the series' UID and ``RECURRENCE-ID`` (the
    occurrence), at the meeting's own time;
  - otherwise the rule already says it, and nothing more is written.

  A meeting of a series that is not on the series' current rule (the rule
  changed since) is a single meeting. A rule the RRULE subset cannot write
  falls back to one event per occurrence in the window.

``DESCRIPTION`` holds only the link: never the agenda, notes, summary or
transcript, and no ``ATTENDEE``: participants' addresses are not exported.
``STATUS:CANCELLED`` is never written.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from icalendar import Event

from specivo.core.app_url import absolute_url
from specivo.models.meeting import Meeting
from specivo.models.meeting_series import MeetingSeries
from specivo.services import meeting_series_rule
from specivo.services.calendar_meetings import (
    Taken,
    occurrences,
    scope_clauses,
    scope_meetings,
    scope_series,
    series_url,
    taken_occurrences,
)
from specivo.services.calendar_model import MAX_ITEMS, CalendarQuery
from specivo.services.entity_link_types import meeting_url
from specivo.services.ics_events import (
    FEED_MEETINGS,
    FeedContext,
    FeedKind,
    clean_text,
    describe,
    new_event,
    register_feed_kind,
)
from specivo.services.ics_rrule import export_rule

logger = logging.getLogger(__name__)

_Dated = tuple[date, Event]


@dataclass(slots=True)
class _Feed:
    """One feed's meetings: the ones the owner may open in scope (by id), and those a series event took."""

    ctx: FeedContext
    zone: tzinfo
    meetings: dict[int, tuple[Meeting, str]]
    used: set[int] = field(default_factory=set)

    def day(self, instant: datetime) -> date:
        return instant.astimezone(self.zone).date()


async def meeting_events(query: CalendarQuery, ctx: FeedContext) -> list[_Dated]:
    """The events of the meetings and series of *query*'s scope (see the module docstring)."""
    clauses = await scope_clauses(query)
    listed = await scope_meetings(query, ctx.since, ctx.until, clauses)
    if len(listed) > MAX_ITEMS:
        logger.warning(
            "Calendar feed of user %s: more meetings than the feed holds; the latest are left out", ctx.owner.id
        )
    feed = _Feed(ctx, query.window.zone, {meeting.id: (meeting, key) for meeting, key in listed})
    series_rows = await scope_series(query, clauses)
    # Every taken occurrence from the window's start on: the rule's end is capped at the window's (below).
    taken = await taken_occurrences(query, [series.id for series, _key in series_rows], ctx.since, None)
    out: list[_Dated] = []
    for series, key in series_rows:
        out += _series_events(feed, series, key, taken.get(series.id, {}))
    for meeting_id, (meeting, key) in feed.meetings.items():
        if meeting_id not in feed.used:
            out.append((feed.day(meeting.starts_at), _meeting_event(ctx, meeting, key)))
    return out


def _location(event: Event, location: str | None) -> None:
    if location and (text := clean_text(location, single_line=True)):
        event.add("location", text)


def _link(event: Event, path: str) -> None:
    url = absolute_url(path)
    event.add("description", clean_text(describe(url)))
    event.add("url", url)


def _meeting_event(ctx: FeedContext, meeting: Meeting, key: str) -> Event:
    """A single meeting: UTC times, its location and link."""
    event = new_event(
        ctx.uid("meeting", meeting.id), f"{key} {meeting.title}", meeting.updated_at, meeting.lock_version
    )
    event.add("dtstart", meeting.starts_at.astimezone(UTC))
    if meeting.ends_at is not None:
        event.add("dtend", meeting.ends_at.astimezone(UTC))
    _location(event, meeting.location)
    _link(event, meeting_url(key, meeting.number))
    return event


def _differs(meeting: Meeting, series: MeetingSeries, at: datetime) -> bool:
    """Whether *meeting* shows something else than the rule says of occurrence *at*."""
    end = at + timedelta(minutes=series.duration_minutes)
    return (
        meeting.starts_at.astimezone(UTC) != at
        or meeting.ends_at is None
        or meeting.ends_at.astimezone(UTC) != end
        or meeting.title != series.title
        or (meeting.location or "") != (series.location or "")
    )


def _sort_taken(
    feed: _Feed, series: MeetingSeries, taken: dict[datetime, Taken], on_rule: set[datetime]
) -> tuple[set[datetime], list[tuple[datetime, Meeting]]]:
    """The occurrences on the rule that have a meeting: those to exclude, and the meetings that override theirs.

    A meeting the owner may open in scope is taken by the series event (``feed.used``); one off the rule
    is not looked at here (it is a single meeting).
    """
    excluded: set[datetime] = set()
    overrides: list[tuple[datetime, Meeting]] = []
    for at, row in taken.items():
        if at not in on_rule:
            continue
        meeting_id = row.meeting_id
        found = feed.meetings.get(meeting_id)
        if found is None:
            excluded.add(at)  # cancelled, hidden from the owner, out of scope, or moved out of the window
            continue
        feed.used.add(meeting_id)
        if _differs(found[0], series, at):
            overrides.append((at, found[0]))
    return excluded, overrides


def _series_events(feed: _Feed, series: MeetingSeries, key: str, taken: dict[datetime, Taken]) -> list[_Dated]:
    """The recurring event of *series* with its overrides; single events when RRULE cannot say the rule."""
    ctx = feed.ctx
    on_rule = set(occurrences(series, ctx.since, ctx.until))
    excluded, overrides = _sort_taken(feed, series, taken, on_rule)
    try:
        spec = meeting_series_rule.build_spec(series)
        export = export_rule(spec, ctx.since, ctx.until, taken=excluded, all_day=False)
        zone = ZoneInfo(series.timezone)
    except ValueError, ZoneInfoNotFoundError:  # UnsupportedRuleError, or a stored rule or zone that fails
        logger.warning("Calendar feed: meeting series %s is written as single events", series.id)
        return _single_events(feed, series, key, sorted(on_rule - excluded - {at for at, _m in overrides}), overrides)
    if export is None:
        return [(feed.day(m.starts_at), _override(ctx, series, key, at, m, zone)) for at, m in overrides]
    first, exdates = export.local_times()
    seen = [row for at, row in taken.items() if at in on_rule and row.meeting_id in feed.meetings]
    event = _series_event(series, key, ctx.uid("meeting-series", series.id), seen, len(excluded))
    event.add("dtstart", first)
    event.add("dtend", (export.first + timedelta(minutes=series.duration_minutes)).astimezone(zone))
    event.add("rrule", _capped(export.rrule, max(on_rule, default=export.first)))
    if exdates:
        event.add("exdate", list(exdates))
    out: list[_Dated] = [(feed.day(export.first), event)]
    out += [(feed.day(m.starts_at), _override(ctx, series, key, at, m, zone)) for at, m in overrides]
    return out


def _capped(rrule: dict[str, list[Any]], last: datetime) -> dict[str, list[Any]]:
    """*rrule* ending at *last* (the last occurrence in the feed's window) at the latest.

    Exceptions are only known inside the window; an open rule would show a cancelled or hidden occurrence
    beyond it again. The window moves with every read, so the series goes on as time passes.
    """
    ends = rrule.get("UNTIL")
    if ends and ends[0] <= last:
        return rrule
    return {**rrule, "UNTIL": [last.astimezone(UTC)]}


def _series_event(series: MeetingSeries, key: str, uid: str, seen: Iterable[Taken] = (), excluded: int = 0) -> Event:
    """An event of *series*; its sequence and stamp also follow its occurrences' changes, so a client takes them.

    *seen* are the meetings of its occurrences the owner may open in this feed: their versions and stamps
    count. Of the others only their number counts (*excluded*, the ``EXDATE``s the event shows anyway):
    the edits of a meeting the owner may not open never reach the feed.
    """
    rows = list(seen)
    sequence = max([series.lock_version or 0, *(row.lock_version or 0 for row in rows)]) + excluded
    stamps = [stamp for stamp in (series.updated_at, *(row.updated_at for row in rows)) if stamp is not None]
    event = new_event(uid, f"{key} {series.title}", max(stamps) if stamps else None, sequence)
    _location(event, series.location)
    _link(event, series_url(key, series.id))
    return event


def _override(
    ctx: FeedContext, series: MeetingSeries, key: str, at: datetime, meeting: Meeting, zone: ZoneInfo
) -> Event:
    """The occurrence *at* of the series event, replaced by its meeting's own time, title and location."""
    sequence = max(series.lock_version or 0, meeting.lock_version or 0)
    event = new_event(ctx.uid("meeting-series", series.id), f"{key} {meeting.title}", meeting.updated_at, sequence)
    event.add("recurrence-id", at.astimezone(zone))
    event.add("dtstart", meeting.starts_at.astimezone(UTC))
    if meeting.ends_at is not None:
        event.add("dtend", meeting.ends_at.astimezone(UTC))
    _location(event, meeting.location)
    _link(event, meeting_url(key, meeting.number))
    return event


def _single_events(
    feed: _Feed, series: MeetingSeries, key: str, virtual: list[datetime], overrides: list[tuple[datetime, Meeting]]
) -> list[_Dated]:
    """The fallback: one event per occurrence without a meeting, and the series' differing meetings as single ones."""
    ctx = feed.ctx
    duration = timedelta(minutes=series.duration_minutes)
    out: list[_Dated] = []
    for at in virtual:
        event = _series_event(series, key, ctx.uid("meeting-series", f"{series.id}-{at:%Y%m%dT%H%M%SZ}"))
        event.add("dtstart", at)
        event.add("dtend", at + duration)
        out.append((feed.day(at), event))
    out += [(feed.day(m.starts_at), _meeting_event(ctx, m, key)) for _at, m in overrides]
    return out


register_feed_kind(FeedKind(FEED_MEETINGS, frozenset(), meeting_events))
