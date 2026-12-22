"""ICS feeds: a person's or a project's calendar items as an iCalendar document.

:func:`build_feed` writes the body of ``GET /calendar/feeds/{token}.ics``
(:mod:`specivo.services.calendar_feed_delivery`) with the ``icalendar``
library, which folds lines and escapes text. Everything is evaluated **as the
feed's owner, at request time**: the items come from
:meth:`~specivo.services.calendar_service.CalendarService.items` with the
owner as reader, so a hidden item is absent and a project the owner lost
gives an empty, valid calendar.

**Window.** The owner's days from 30 days back to 365 ahead (their profile
time zone), at most 2,000 events.

**Events** (wiki "Calendar and Scheduling", 5. ICS feeds):

- issues: all-day on the due date (``VALUE=DATE``, end exclusive), or from
  start to due when the feed's ``issue_span`` is ``span`` (then an issue with
  both dates is read once, as its span, and one with a due date alone on that
  date); closed issues drop out; ``SUMMARY`` ``ACME-41 Export invoices as CSV``;
- versions on their date, sprints from start to end, all-day;
- recurring patterns (:mod:`specivo.services.ics_patterns`): one event with
  ``RRULE`` and ``EXDATE``, or single events for 180 days when RRULE cannot
  say the pattern;
- meetings and meeting series (:mod:`specivo.services.ics_meetings`): a
  meeting in UTC with its location; a series as one ``RRULE`` event in its
  zone with ``EXDATE`` and ``RECURRENCE-ID`` overrides. Their description is
  the link alone.

``UID`` is ``<kind>-<id>@<host>`` (host of ``APP_URL``), ``DTSTAMP`` the
item's last change and ``SEQUENCE`` its ``lock_version``, so an unchanged
item writes the same bytes on every request. Versions and sprints have no
``lock_version`` (no optimistic locking): their ``SEQUENCE`` stays 0 and an
edit shows in ``DTSTAMP`` (``updated_at``) alone. ``URL`` is absolute
(``APP_URL`` plus ``STEALTH_PREFIX``). ``DESCRIPTION`` holds the status, the
assignee and the link only, never an issue's text or comments. Text is
stripped of control characters before the library escapes it, so no value
can start a property or a component of its own.

**Adding a kind** (requests, later):

1. a calendar provider for its items
   (:func:`~specivo.services.calendar_service.register_provider`);
2. :func:`register_feed_kind` with the feed kind's name (what a feed's
   ``options.kinds`` lists), the calendar kinds it reads, and optionally an
   :class:`EventSource` for events that are not calendar items (a meeting
   series as one ``RRULE`` event);
3. :func:`register_event_builder` for its calendar kind when the default does
   not fit: an all-day item becomes an all-day event, a timed one an event
   with ``DTSTART``/``DTEND`` in UTC. :func:`zoned_start` writes a
   ``DTSTART;TZID=...``; the ``VTIMEZONE`` of every zone used is added at the
   end.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any, Protocol
from urllib.parse import urlsplit

from icalendar import Calendar, Event, vDuration, vText
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.app_url import absolute_url
from specivo.core.config import get_settings
from specivo.core.exceptions import AnonymousAccessDeniedError, NotFoundError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.i18n import recipient_locale, recipient_timezone
from specivo.core.time_window import TimeWindow
from specivo.models.issue import Issue
from specivo.models.user import User
from specivo.services import calendar_service
from specivo.services.calendar_access import resolve_scope
from specivo.services.calendar_model import (
    ISSUE_DUE,
    ISSUE_SPAN,
    ISSUE_START,
    SPRINT,
    VERSION,
    CalendarItem,
    CalendarQuery,
    CalendarScope,
)

#: The feed kinds a feed may list in ``options.kinds``.
FEED_ISSUES = "issues"
FEED_VERSIONS = "versions"
FEED_SPRINTS = "sprints"
FEED_RECURRING = "recurring"
FEED_MEETINGS = "meetings"

#: How an issue is shown: on its due date, or from its start to its due date.
SPAN_DUE = "due"
SPAN_SPAN = "span"
ISSUE_SPANS: tuple[str, ...] = (SPAN_DUE, SPAN_SPAN)

DAYS_BACK = 30
DAYS_AHEAD = 365
MAX_EVENTS = 2000
#: How far ahead a pattern RRULE cannot express is written as single events.
FALLBACK_DAYS = 180

PRODID = "-//Specivo//Calendar feed//EN"

logger = logging.getLogger(__name__)

#: Characters iCalendar text may not hold (RFC 5545 CONTROL, plus the C1 controls), and
#: line breaks: CR/LF and the Unicode ones some readers split lines on (NEL, U+2028, U+2029).
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_BREAK_RE = re.compile(r"\s*[\r\n\x85\u2028\u2029]+\s*")

#: The UID prefix of each calendar kind; a kind not listed uses its own name.
_UID_PREFIX = {ISSUE_DUE: "issue", ISSUE_START: "issue", ISSUE_SPAN: "issue", VERSION: "version", SPRINT: "sprint"}
_ISSUE_KINDS = frozenset({ISSUE_DUE, ISSUE_START, ISSUE_SPAN})


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FeedOptions:
    """What a feed includes (``kinds``) and how it shows issues (``issue_span``)."""

    kinds: frozenset[str]
    issue_span: str = SPAN_DUE

    @classmethod
    def from_stored(cls, data: dict[str, Any] | None) -> FeedOptions:
        """The options a row holds; tolerant: a kind no longer offered is dropped, no list at all means every kind.

        A list whose kinds were all retired gives no kinds (an empty feed), never more than the owner chose.
        """
        data = data if isinstance(data, dict) else {}
        stored = data.get("kinds")
        kinds = frozenset(k for k in stored if k in feed_kinds()) if isinstance(stored, list) and stored else None
        span = data.get("issue_span")
        return cls(kinds=feed_kinds() if kinds is None else kinds, issue_span=span if span in ISSUE_SPANS else SPAN_DUE)

    def stored(self) -> dict[str, Any]:
        """The JSON a row keeps (``alarms`` is always false: feeds carry no alarms)."""
        return {"kinds": sorted(self.kinds), "issue_span": self.issue_span, "alarms": False}


def parse_feed_kinds(values: Iterable[str] | None) -> frozenset[str]:
    """The feed kinds asked for; every kind when none; 422 (``kinds``) for an unknown one."""
    wanted = frozenset(v.strip().lower() for v in values or () if v.strip())
    unknown = wanted - feed_kinds()
    if unknown:
        raise ValidationError(
            f"Unknown kinds: {', '.join(sorted(unknown))[:200]}; use {', '.join(sorted(feed_kinds()))}",
            field="kinds",
        )
    return wanted or feed_kinds()


# ---------------------------------------------------------------------------
# Hooks: feed kinds, event builders, event sources
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FeedContext:
    """What an event builder or source knows about the feed being written."""

    owner: User
    options: FeedOptions
    host: str
    now: datetime
    #: The window's bounds (UTC): the owner's first day's start and the day after the last.
    since: datetime
    until: datetime
    #: The assignee's name of each issue in the feed, by issue id.
    assignees: dict[int, str] = field(default_factory=dict)

    def uid(self, prefix: str, ident: object) -> str:
        """A stable UID: ``<prefix>-<ident>@<host>``."""
        return f"{prefix}-{ident}@{self.host}"


class EventSource(Protocol):
    """Events that are not calendar items (a pattern or a meeting series as one ``RRULE`` event).

    Returns ``(sort key, event)`` pairs; the sort key is the event's first
    day, so the feed keeps the earliest events under its cap.
    """

    def __call__(self, query: CalendarQuery, ctx: FeedContext) -> Awaitable[list[tuple[date, Event]]]: ...


#: Writes one calendar item as an event; None leaves it out.
EventBuilder = Callable[[CalendarItem, FeedContext], Event | None]


@dataclass(frozen=True, slots=True)
class FeedKind:
    """A kind a feed may include: the calendar kinds it reads, and an optional source of other events."""

    name: str
    calendar_kinds: frozenset[str]
    source: EventSource | None = None


_FEED_KINDS: dict[str, FeedKind] = {}
_BUILDERS: dict[str, EventBuilder] = {}


def register_feed_kind(kind: FeedKind) -> None:
    """Offer *kind* to feeds; its name must be new (``ValueError`` otherwise)."""
    if kind.name in _FEED_KINDS:
        raise ValueError(f"Feed kind already registered: {kind.name!r}")
    _FEED_KINDS[kind.name] = kind


def register_event_builder(calendar_kind: str, builder: EventBuilder) -> None:
    """Write items of *calendar_kind* with *builder* instead of the default all-day or timed event."""
    if calendar_kind in _BUILDERS:
        raise ValueError(f"Event builder already registered: {calendar_kind!r}")
    _BUILDERS[calendar_kind] = builder


def feed_kinds() -> frozenset[str]:
    """Every feed kind a feed may list."""
    return frozenset(_FEED_KINDS)


# ---------------------------------------------------------------------------
# Text and event helpers
# ---------------------------------------------------------------------------


def clean_text(value: object, *, single_line: bool = False) -> str:
    """*value* as iCalendar text: NFC, no control characters; *single_line* joins lines with a space."""
    text = unicodedata.normalize("NFC", str(value or ""))
    text = _BREAK_RE.sub(" " if single_line else "\n", text)
    return _CONTROL_RE.sub("", text).strip()


def new_event(uid: str, summary: str, changed: datetime | None, sequence: int | None) -> Event:
    """An event with its ``UID``, ``SUMMARY``, ``DTSTAMP`` (*changed*, UTC) and ``SEQUENCE``."""
    event = Event()
    event.add("uid", uid)
    event.add("dtstamp", (changed or datetime(2000, 1, 1, tzinfo=UTC)).astimezone(UTC))
    event.add("summary", clean_text(summary, single_line=True))
    event.add("sequence", max(0, int(sequence or 0)))
    return event


def all_day(event: Event, first: date, last: date | None = None) -> Event:
    """Make *event* all-day from *first* to *last* (inclusive; one day without it): ``VALUE=DATE``, end exclusive."""
    event.add("dtstart", first)
    event.add("dtend", (last or first) + timedelta(days=1))
    event.add("transp", "TRANSPARENT")
    return event


def zoned_start(event: Event, start: datetime, end: datetime | None = None) -> Event:
    """``DTSTART;TZID=<zone>`` (and ``DTEND``) from aware *start* in its IANA zone; the ``VTIMEZONE`` follows."""
    event.add("dtstart", start)
    if end is not None:
        event.add("dtend", end.astimezone(start.tzinfo))
    return event


def describe(url: str, *, status: str | None = None, assignee: str | None = None) -> str:
    """The description: status, assignee and link only."""
    lines = []
    if status:
        lines.append(_("Status: %(status)s") % {"status": clean_text(status, single_line=True)})
    if assignee:
        lines.append(_("Assignee: %(name)s") % {"name": clean_text(assignee, single_line=True)})
    lines.append(url)
    return "\n".join(lines)


def _summary(item: CalendarItem) -> str:
    if item.kind in _ISSUE_KINDS and item.ref:
        return f"{item.ref} {item.title}"
    return f"{item.project_key} {item.title}"


def _default_event(item: CalendarItem, ctx: FeedContext) -> Event | None:
    """An all-day item as an all-day event, a timed one with ``DTSTART``/``DTEND`` in UTC."""
    if item.source_id is None:
        return None
    url = absolute_url(item.url)
    event = new_event(
        ctx.uid(_UID_PREFIX.get(item.kind, item.kind), item.source_id),
        _summary(item),
        item.updated_at,
        item.lock_version,
    )
    if item.all_day:
        first = item.start if not isinstance(item.start, datetime) else item.start.date()
        last = item.end if isinstance(item.end, date) and not isinstance(item.end, datetime) else None
        all_day(event, first, last)
    else:
        start = item.start if isinstance(item.start, datetime) else datetime.combine(item.start, time.min, UTC)
        event.add("dtstart", start.astimezone(UTC))
        if isinstance(item.end, datetime):
            event.add("dtend", item.end.astimezone(UTC))
    assignee = ctx.assignees.get(item.source_id) if item.kind in _ISSUE_KINDS else None
    event.add("description", clean_text(describe(url, status=item.status, assignee=assignee)))
    event.add("url", url)
    return event


# ---------------------------------------------------------------------------
# The feed
# ---------------------------------------------------------------------------


def feed_host() -> str:
    """The host UIDs are made with: ``APP_URL``'s, or ``specivo.invalid`` without one."""
    return urlsplit(get_settings().app_url.strip()).hostname or "specivo.invalid"


def _calendar_kinds(options: FeedOptions) -> frozenset[str]:
    kinds: set[str] = set()
    for name in options.kinds:
        kinds |= _FEED_KINDS[name].calendar_kinds
    if FEED_ISSUES in options.kinds and options.issue_span == SPAN_SPAN:
        kinds.add(ISSUE_SPAN)
    return frozenset(kinds)


def empty_calendar(name: str) -> Calendar:
    """A calendar with its header and no events."""
    cal = Calendar()
    cal.add("prodid", PRODID)
    cal.add("version", "2.0")
    cal.add("calscale", "GREGORIAN")
    cal.add("method", "PUBLISH")
    cal.add("x-wr-calname", vText(clean_text(name, single_line=True)))
    # How often a client should read the feed again: the de-facto header and the RFC 7986 one.
    cal.add("x-published-ttl", vDuration(timedelta(minutes=15)))
    cal.add("refresh-interval", vDuration(timedelta(minutes=15)), parameters={"VALUE": "DURATION"})
    return cal


async def build_feed(
    session: AsyncSession,
    owner: User,
    scope: CalendarScope,
    options: FeedOptions,
    *,
    name: str = "Specivo",
    now: datetime | None = None,
) -> bytes:
    """The feed's iCalendar bytes, evaluated as *owner* now; empty when the scope is no longer theirs."""
    moment = (now or calendar_service.utc_now()).astimezone(UTC)
    zone = recipient_timezone(owner.timezone)
    today = moment.astimezone(zone).date()
    since = calendar_service.day_start(today - timedelta(days=DAYS_BACK), zone)
    until = calendar_service.day_start(today + timedelta(days=DAYS_AHEAD + 1), zone)
    cal = empty_calendar(name)
    ctx = FeedContext(owner=owner, options=options, host=feed_host(), now=moment, since=since, until=until)
    with recipient_locale(owner.language):
        try:
            events = await _events(session, scope, ctx)
        except NotFoundError, AnonymousAccessDeniedError:
            events = []
    for _key, event in sorted(events, key=lambda pair: (pair[0], str(pair[1].get("uid"))))[:MAX_EVENTS]:
        cal.add_component(event)
    cal.add_missing_timezones()
    body: bytes = cal.to_ical()
    return body


async def _events(session: AsyncSession, scope: CalendarScope, ctx: FeedContext) -> list[tuple[date, Event]]:
    window = TimeWindow(since=ctx.since, until=ctx.until)
    max_days = DAYS_BACK + DAYS_AHEAD + 1
    frame = calendar_service.calendar_window(window, ctx.owner.timezone, ctx.now, max_days=max_days)
    resolved = await resolve_scope(session, ctx.owner, scope)
    kinds = _calendar_kinds(ctx.options)
    out: list[tuple[date, Event]] = []
    if kinds:
        result = await calendar_service.CalendarService().items(
            session,
            ctx.owner,
            scope,
            window,
            kinds,
            now=ctx.now,
            max_days=max_days,
            open_only=True,
            span_replaces_due=ISSUE_SPAN in kinds,
        )
        if result.truncated:
            logger.warning(
                "Calendar feed of user %s: more items than the feed holds; the latest are left out", ctx.owner.id
            )
        items = result.items
        ctx.assignees.update(await _assignee_names(session, items))
        out += _item_events(items, ctx, frame.zone)
    # A feed leaves the instance: restricted meetings only when the owner is in them (administrators too).
    query = CalendarQuery(
        session=session, reader=ctx.owner, scope=resolved, window=frame, kinds=kinds, own_restricted_only=True
    )
    for name in sorted(ctx.options.kinds):
        source = _FEED_KINDS[name].source
        if source is not None:
            out += await source(query, ctx)
    return out


def _item_events(items: list[CalendarItem], ctx: FeedContext, zone: tzinfo) -> list[tuple[date, Event]]:
    """One event per UID; an issue shown as a span replaces its due-date event."""
    chosen: dict[str, tuple[date, Event]] = {}
    for item in items:
        event = _BUILDERS.get(item.kind, _default_event)(item, ctx)
        if event is None:
            continue
        uid = str(event.get("uid"))
        if uid not in chosen or item.kind == ISSUE_SPAN:
            chosen[uid] = (item.first_day(zone), event)
    return list(chosen.values())


async def _assignee_names(session: AsyncSession, items: list[CalendarItem]) -> dict[int, str]:
    """The assignee's display name of each issue among *items* (the issues are ones the owner may see)."""
    ids = {item.source_id for item in items if item.kind in _ISSUE_KINDS and item.source_id is not None}
    if not ids:
        return {}
    rows = await session.execute(
        select(Issue.id, User.display_name).join(User, User.id == Issue.assigned_to_id).where(Issue.id.in_(ids))
    )
    return {issue_id: name for issue_id, name in rows.tuples()}


async def _pattern_events(query: CalendarQuery, ctx: FeedContext) -> list[tuple[date, Event]]:
    from specivo.services.ics_patterns import pattern_events

    return await pattern_events(query, ctx)


register_feed_kind(FeedKind(FEED_ISSUES, frozenset({ISSUE_DUE})))
register_feed_kind(FeedKind(FEED_VERSIONS, frozenset({VERSION})))
register_feed_kind(FeedKind(FEED_SPRINTS, frozenset({SPRINT})))


async def _meeting_events(query: CalendarQuery, ctx: FeedContext) -> list[tuple[date, Event]]:
    from specivo.services.ics_meetings import meeting_events

    return await meeting_events(query, ctx)


register_feed_kind(FeedKind(FEED_RECURRING, frozenset(), _pattern_events))
register_feed_kind(FeedKind(FEED_MEETINGS, frozenset(), _meeting_events))
