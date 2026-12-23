"""The values of the calendar items service (:mod:`specivo.services.calendar_service`).

A :class:`CalendarItem` is one scheduled thing as every calendar surface
shows it: the agenda (REST and MCP), the calendar pages, the ICS feeds and
the timeline. Items of the built-in kinds are all-day (an issue's due or
start date, a version's date, a sprint's range, a recurring pattern's next
occurrences); meetings are timed, with a time zone.

The window is a :class:`CalendarWindow`: the reader's ``since`` / ``until``
instants (:mod:`specivo.core.time_window`) with the days they cover in the
reader's time zone, and "today" there. An all-day item belongs to the window
when its day (or one day of its span) is one of those days.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import TYPE_CHECKING, Any, ClassVar, Protocol

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User

# Kinds of items.
ISSUE_DUE = "issue_due"
ISSUE_START = "issue_start"
ISSUE_SPAN = "issue_span"
VERSION = "version"
SPRINT = "sprint"
RECURRING = "recurring"
MEETING = "meeting"

# Markers: rules computed with the items (see :mod:`specivo.services.calendar_markers`).
OVERDUE = "overdue"
DUE_AFTER_VERSION = "due_after_version"
DUE_AFTER_SPRINT = "due_after_sprint"
STARTS_BEFORE_PREDECESSOR_ENDS = "starts_before_predecessor_ends"
VERSION_OVERDUE = "version_overdue"

# Scopes.
SCOPE_ME = "me"
SCOPE_PROJECT = "project"
SCOPE_USER = "user"

#: The longest window, in days of the reader's calendar.
MAX_WINDOW_DAYS = 366
#: The most items one answer holds; ``truncated`` says there were more.
MAX_ITEMS = 2000
#: The most overdue issues (due before the window) one answer lists; ``overdue_truncated`` says there were more.
MAX_OVERDUE = 200
#: The default window: today and the next seven days.
DEFAULT_DAYS_AHEAD = 7
#: The longest scope text read at all.
MAX_SCOPE_CHARS = 200
#: The most kinds one read names (REST and MCP alike, comma-separated parts counted one by one).
MAX_KINDS = 20

#: Kinds whose title already names the item: pages show no ref before it (agents still get it).
_TITLED_KINDS = frozenset({VERSION, SPRINT, RECURRING})


@dataclass(frozen=True, slots=True)
class Marker:
    """A rule an item breaks, with what it was compared with.

    ``ref`` names another item (the predecessor of
    ``starts_before_predecessor_ends``), ``name`` the version or sprint, and
    ``on`` the date the rule compared with. Every one of them is something
    the reader may see; a marker that would need a hidden item is not set.
    """

    code: str
    ref: str | None = None
    name: str | None = None
    on: date | None = None

    @property
    def at_risk(self) -> bool:
        """Every marker but ``overdue`` puts an item at risk."""
        return self.code != OVERDUE

    @property
    def reason(self) -> str:
        """What the marker compared with, as ``1.4.0: 2026-12-01`` or ``ACME-12 due 2026-12-04``; "" when nothing."""
        on = self.on.isoformat() if self.on is not None else ""
        if self.ref:
            return f"{self.ref} due {on}".strip()
        if self.name:
            return f"{self.name}: {on}" if on else self.name
        return on

    def as_dict(self) -> dict[str, Any]:
        """The marker as JSON: ``code``, ``at_risk`` and the parts that are set."""
        out: dict[str, Any] = {"code": self.code, "at_risk": self.at_risk}
        if self.ref is not None:
            out["ref"] = self.ref
        if self.name is not None:
            out["name"] = self.name
        if self.on is not None:
            out["date"] = self.on.isoformat()
        return out


@dataclass(frozen=True, slots=True)
class CalendarItem:
    """One scheduled thing in a window.

    All-day items (``all_day``) have dates: ``start`` and, for a span,
    ``end`` (the last day, inclusive). Timed items have aware ``start`` and
    ``end`` instants and the ``timezone`` they were planned in. ``ref`` is
    the item's ref in the item-ref grammar (``ACME-12``) when its kind has
    one (``version:ACME/1.4.0``, ``pattern:ACME/3`` for plans), else None;
    ``url`` is always set. ``source_id`` is the id of the row
    behind it (issue, version, sprint, pattern), ``updated_at`` and
    ``lock_version`` its last change, for feeds that need stable UIDs and
    sequence numbers.
    """

    kind: str
    title: str
    url: str
    project_key: str
    start: date | datetime
    end: date | datetime | None = None
    all_day: bool = True
    timezone: str | None = None
    ref: str | None = None
    status: str | None = None
    closed: bool = False
    markers: tuple[Marker, ...] = ()
    source_id: int | None = None
    updated_at: datetime | None = None
    lock_version: int | None = None
    #: The occurrence instant of a recurring item or of a meeting of a series (UTC), else None.
    occurrence_at: datetime | None = None
    #: The meeting series of an occurrence that has no meeting yet, else None.
    series_id: int | None = None

    @property
    def at_risk(self) -> bool:
        """Whether a marker other than ``overdue`` is set."""
        return any(marker.at_risk for marker in self.markers)

    @property
    def display_ref(self) -> str | None:
        """The ref a page shows before the title: none for a version, sprint or pattern, whose title names it."""
        return None if self.kind in _TITLED_KINDS else self.ref

    def typed_bounds(self) -> dict[str, str | None]:
        """``start_date``/``end_date`` (all-day) or ``start_at``/``end_at`` (timed), as ISO texts; the rest None."""
        if self.all_day:
            return {
                "start_date": _date_of(self.start).isoformat(),
                "end_date": _date_of(self.end).isoformat() if self.end is not None else None,
                "start_at": None,
                "end_at": None,
            }
        return {
            "start_date": None,
            "end_date": None,
            "start_at": self.start.isoformat(),
            "end_at": self.end.isoformat() if self.end is not None else None,
        }

    def first_day(self, zone: tzinfo) -> date:
        """The day the item starts on, in *zone* for a timed item."""
        return _day_of(self.start, zone)

    def listed_on(self, window: CalendarWindow) -> date:
        """The one day an agenda lists the item on: its first day, or the window's first day for a span begun before."""
        return max(self.first_day(window.zone), window.first_day)

    def as_dict(self, window: CalendarWindow) -> dict[str, Any]:
        """The item as JSON, with ``date``: the day it is listed on in the reader's time zone."""
        out: dict[str, Any] = {
            "kind": self.kind,
            "ref": self.ref,
            "url": self.url,
            "title": self.title,
            "project": self.project_key,
            "date": self.listed_on(window).isoformat(),
            "start": self.start.isoformat(),
            "end": self.end.isoformat() if self.end is not None else None,
            "all_day": self.all_day,
            **self.typed_bounds(),
            "status": self.status,
            "closed": self.closed,
            "at_risk": self.at_risk,
            "markers": [marker.as_dict() for marker in self.markers],
        }
        if self.timezone is not None:
            out["timezone"] = self.timezone
        if self.series_id is not None:
            out["series_id"] = self.series_id
        return out


def _date_of(value: date | datetime) -> date:
    """The date of an all-day bound (a date-time one is taken at its own date)."""
    return value.date() if isinstance(value, datetime) else value


def _day_of(value: date | datetime, zone: tzinfo) -> date:
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return moment.astimezone(zone).date()
    return value


@dataclass(frozen=True, slots=True)
class CalendarWindow:
    """The window of one read: aware UTC ``since`` (inclusive) and ``until`` (exclusive), in the reader's zone."""

    since: datetime
    until: datetime
    zone: tzinfo
    zone_name: str
    today: date
    now: datetime

    @property
    def empty(self) -> bool:
        """``since == until``: a valid window that holds nothing."""
        return self.until <= self.since

    @property
    def first_day(self) -> date:
        """The reader's day ``since`` falls on."""
        return self.since.astimezone(self.zone).date()

    @property
    def last_day(self) -> date:
        """The reader's last day the window touches (the day before ``until`` when it is a midnight)."""
        return (self.until - timedelta(microseconds=1)).astimezone(self.zone).date()

    @property
    def days(self) -> int:
        """How many of the reader's days the window touches (0 when empty)."""
        return 0 if self.empty else (self.last_day - self.first_day).days + 1

    def has_day(self, day: date | None) -> bool:
        """Whether the reader's *day* is one of the window's days."""
        return day is not None and not self.empty and self.first_day <= day <= self.last_day

    def overlaps(self, first: date | None, last: date | None) -> bool:
        """Whether the days ``first..last`` (either may be missing, not both) touch the window."""
        start, end = first or last, last or first
        if start is None or end is None or self.empty:
            return False
        return start <= self.last_day and end >= self.first_day

    def as_dict(self) -> dict[str, Any]:
        """The window's echo: bounds, zone and today."""
        return {
            "since": self.since.isoformat(),
            "until": self.until.isoformat(),
            "timezone": self.zone_name,
            "today": self.today.isoformat(),
            "first_day": self.first_day.isoformat() if not self.empty else None,
            "last_day": self.last_day.isoformat() if not self.empty else None,
        }


@dataclass(frozen=True, slots=True)
class CalendarScope:
    """Whose items: ``me``, ``project:KEY`` or ``user:<login>`` (``value`` is the key or login as written)."""

    kind: str
    value: str | None = None

    @property
    def text(self) -> str:
        """The scope as written in a request."""
        return self.kind if self.value is None else f"{self.kind}:{self.value}"


@dataclass(frozen=True, slots=True)
class ResolvedScope:
    """A scope the reader may read: the person (``me``, ``user:``) or the project (``project:``)."""

    scope: CalendarScope
    subject: User | None = None
    project: Project | None = None
    #: The reader's ``calendar_access.readable_issues_clause``, when the caller has built it already (the
    #: timeline builds it once per read); None: each read builds it (``calendar_access.query_readable``).
    #: Set it with :meth:`with_readable`, which ties it to its reader; read it with :meth:`readable_for`.
    readable: ColumnElement[bool] | None = field(default=None, compare=False, repr=False)
    #: The id of the reader :attr:`readable` was built for.
    readable_reader_id: int | None = field(default=None, compare=False, repr=False)

    def with_readable(self, reader: User, clause: ColumnElement[bool]) -> ResolvedScope:
        """This scope carrying *clause*, *reader*'s ``readable_issues_clause``."""
        return replace(self, readable=clause, readable_reader_id=reader.id)

    def readable_for(self, reader: User) -> ColumnElement[bool] | None:
        """The clause this scope carries if it was built for *reader*; None (build it afresh) for anyone else.

        A scope resolved for one reader and passed to a read of another must never lend the first one's
        visibility: the other reader's read then builds its own clause.
        """
        if self.readable is None or self.readable_reader_id is None or self.readable_reader_id != reader.id:
            return None
        return self.readable

    @property
    def subject_id(self) -> int:
        """The person's id (``me``, ``user:``); ``ValueError`` for a project scope."""
        if self.subject is None:
            raise ValueError(f"Scope {self.scope.text!r} names no person")
        return self.subject.id


@dataclass(frozen=True, slots=True)
class CalendarQuery:
    """One read, as a provider gets it: the reader, the resolved scope, the window and the kinds asked for."""

    session: AsyncSession
    reader: User
    scope: ResolvedScope
    window: CalendarWindow
    kinds: frozenset[str]
    #: Leave closed issues out in SQL, before the limit (the ICS feeds show open work only).
    open_only: bool = False
    #: A project scope narrowed to one person's work: issues assigned to them and patterns whose
    #: template assigns them (versions and sprints stay: they are the project's dates). None: everyone.
    assignee_id: int | None = None
    #: A read that leaves the instance (an ICS feed): restricted meetings only when the reader takes part
    #: in them or wrote them, administrators included.
    own_restricted_only: bool = False
    #: With ``issue_span`` asked too: an issue that has a span item gets no ``issue_due`` item of its own
    #: (the ICS feeds' span mode), so it costs one item of the cap, not two.
    span_replaces_due: bool = False
    #: The most items the caller keeps (the agenda: :data:`MAX_ITEMS`; a grid: its own cap). A provider that
    #: expands without end (meeting series) stops each source after ``limit + 1`` items; the answer is
    #: ``truncated`` when more than ``limit`` were found.
    limit: int = MAX_ITEMS


class CalendarProvider(Protocol):
    """A source of calendar items: the issues, versions and sprints, recurring patterns; later meetings, requests.

    ``kinds`` are the kinds it answers. ``items`` returns the items of the
    kinds in ``query.kinds`` that the reader may see, filtered (visibility,
    scope, window) before any limit, and at most ``MAX_ITEMS + 1`` of them
    so the service can tell that the answer was cut. Register one with
    :func:`specivo.services.calendar_service.register_provider`.
    """

    kinds: ClassVar[frozenset[str]]

    async def items(self, query: CalendarQuery) -> list[CalendarItem]: ...


@dataclass(slots=True)
class CalendarResult:
    """What a read answers: the items in order, the overdue issues before the window, and whether either was cut."""

    scope: CalendarScope
    window: CalendarWindow
    items: list[CalendarItem] = field(default_factory=list)
    overdue: list[CalendarItem] = field(default_factory=list)
    truncated: bool = False
    overdue_truncated: bool = False
    #: The project of a ``project:`` scope as stored (its id and canonical key), for audit rows.
    project_id: int | None = None
    project_key: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """The answer as JSON (the agenda's REST and MCP shape)."""
        return {
            "scope": self.scope.text,
            "window": self.window.as_dict(),
            "items": [item.as_dict(self.window) for item in self.items],
            "overdue": [item.as_dict(self.window) for item in self.overdue],
            "truncated": self.truncated,
            "overdue_truncated": self.overdue_truncated,
        }

    def capped(self, limit: int) -> CalendarResult:
        """This answer with at most *limit* items (the first ones), ``truncated`` when that cut any.

        The pages' month and week grids keep fewer than :data:`MAX_ITEMS`, so a crowded period cannot make a
        page that is megabytes long; the overdue list is kept as it is.
        """
        if len(self.items) <= limit:
            return self
        return replace(self, items=self.items[:limit], truncated=True)

    def by_day(self) -> list[tuple[date, list[CalendarItem]]]:
        """The items grouped by the day they are listed on, days in order (items keep their order)."""
        groups: dict[date, list[CalendarItem]] = {}
        for item in self.items:
            groups.setdefault(item.listed_on(self.window), []).append(item)
        return sorted(groups.items())
