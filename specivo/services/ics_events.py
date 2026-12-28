"""The parts of an ICS feed that every event writer shares: options, the feed context, hooks and event helpers.

:mod:`specivo.services.ics_service` builds the feed; the modules that write
events of one kind (:mod:`specivo.services.ics_patterns`,
:mod:`specivo.services.ics_meetings`) import only this module and register
their own feed kind with :func:`register_feed_kind`, so none of them imports
the feed builder (an import-linter contract keeps it so).

``ics_service`` imports every built-in kind's module, so the full set of
kinds is known once it is imported: read :func:`feed_kinds` (and parse
options) through it, not through this module alone.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

from icalendar import Event

from specivo.core.exceptions import ValidationError
from specivo.core.i18n import gettext as _
from specivo.models.user import User
from specivo.services.calendar_model import CalendarItem, CalendarQuery

#: The feed kinds a feed may list in ``options.kinds``.
FEED_ISSUES = "issues"
FEED_VERSIONS = "versions"
FEED_SPRINTS = "sprints"
FEED_RECURRING = "recurring"
FEED_MEETINGS = "meetings"
FEED_REQUESTS = "requests"

#: How an issue is shown: on its due date, or from its start to its due date.
SPAN_DUE = "due"
SPAN_SPAN = "span"
ISSUE_SPANS: tuple[str, ...] = (SPAN_DUE, SPAN_SPAN)

#: How far ahead a pattern RRULE cannot express is written as single events.
FALLBACK_DAYS = 180

#: Characters iCalendar text may not hold (RFC 5545 CONTROL, plus the C1 controls), and
#: line breaks: CR/LF and the Unicode ones some readers split lines on (NEL, U+2028, U+2029).
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_BREAK_RE = re.compile(r"\s*[\r\n\x85\u2028\u2029]+\s*")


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


def parse_feed_kinds(values: Iterable[str] | None, *, default: frozenset[str] | None = None) -> frozenset[str]:
    """The feed kinds asked for; use the default when none; 422 (``kinds``) for an unknown one."""
    wanted = frozenset(v.strip().lower() for v in values or () if v.strip())
    unknown = wanted - feed_kinds()
    if unknown:
        raise ValidationError(
            f"Unknown kinds: {', '.join(sorted(unknown))[:200]}; use {', '.join(sorted(feed_kinds()))}",
            field="kinds",
        )
    return wanted or (feed_kinds() if default is None else default)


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


def feed_kind(name: str) -> FeedKind:
    """The registered feed kind *name* (``KeyError`` for one never registered)."""
    return _FEED_KINDS[name]


def event_builder(calendar_kind: str) -> EventBuilder | None:
    """The builder registered for *calendar_kind*, or None for the default event."""
    return _BUILDERS.get(calendar_kind)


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


def describe(url: str | None, *, status: str | None = None, assignee: str | None = None) -> str:
    """The description: status, assignee and link only."""
    lines = []
    if status:
        lines.append(_("Status: %(status)s") % {"status": clean_text(status, single_line=True)})
    if assignee:
        lines.append(_("Assignee: %(name)s") % {"name": clean_text(assignee, single_line=True)})
    if url:
        lines.append(url)
    return "\n".join(lines)
