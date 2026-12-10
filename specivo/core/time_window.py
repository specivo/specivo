"""One time window for every read that asks "in this period" or "as it was then".

The link graph, the agenda, the context pack and the briefing pack take the
same three parameters, parsed and checked here and documented once
(:data:`WINDOW_DOCS`):

- ``since``: from this moment on (inclusive);
- ``until``: up to this moment (exclusive);
- ``as_of``: a point in time, for reads that show what existed then. It
  cannot be combined with the other two.

Each value is an ISO date (``2026-11-15``) or date-time
(``2026-11-15T09:00:00+07:00``, ``...Z``). A date, or a date-time without an
offset, is read in the reader's time zone (UTC when they have none): a date
means the start of that day for ``since`` and ``as_of``, and the end of that
day for ``until`` (the start of the next day, exclusive). So
``since=2026-11-15&until=2026-11-15`` is the whole of 15 November.

Every bound comes out as an aware UTC ``datetime``. A reversed window
(``since`` after ``until``) and ``as_of`` with ``since`` or ``until`` are a
:class:`~specivo.core.exceptions.ValidationError` (422) naming the field;
an empty window (``since == until``) is valid and matches nothing.

Usage::

    window = parse_window(since, until, as_of, tz=user.timezone)
    stmt = stmt.where(window.clause(Model.created_at))   # SQL bound
    keep = [row for row in rows if window.contains(row.at)]  # in Python
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any

from sqlalchemy import and_, true
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.exceptions import ValidationError
from specivo.core.i18n import recipient_timezone

SINCE = "since"
UNTIL = "until"
AS_OF = "as_of"
# What ``as_of`` answers: what existed at that time and still exists. Removed things are not brought back.
AS_OF_SEMANTICS = "created_before"
# The longest text taken as a bound; anything longer is no ISO date or date-time.
MAX_BOUND_CHARS = 40

_FORMAT_HINT = "an ISO date or date-time, e.g. 2026-11-15 or 2026-11-15T09:00:00+07:00"

WINDOW_DOCS: dict[str, str] = {
    SINCE: (
        "From this time on (inclusive): an ISO date (the start of that day) or date-time. A date or a "
        "date-time without an offset is in your time zone."
    ),
    UNTIL: (
        "Up to this time (exclusive): an ISO date (up to the end of that day) or date-time. A date or a "
        "date-time without an offset is in your time zone."
    ),
    AS_OF: (
        "What existed at this time: an ISO date (the start of that day) or date-time; not with since or "
        "until; a date or a date-time without an offset is in your time zone. Things removed since are not "
        "brought back."
    ),
}


@dataclass(frozen=True, slots=True)
class TimeWindow:
    """A parsed window: aware UTC bounds, any of them None. ``TimeWindow()`` is "no filter"."""

    since: datetime | None = None
    until: datetime | None = None
    as_of: datetime | None = None

    @property
    def active(self) -> bool:
        """Whether any bound is set."""
        return self.since is not None or self.until is not None or self.as_of is not None

    def contains(self, at: datetime | None) -> bool:
        """Whether something dated *at* is inside the window; an unknown time is inside only an inactive one."""
        if not self.active:
            return True
        if at is None:
            return False
        moment = _aware(at)
        if self.since is not None and moment < self.since:
            return False
        if self.until is not None and moment >= self.until:
            return False
        return self.as_of is None or moment <= self.as_of

    def existed(self, created_at: datetime | None) -> bool:
        """Whether something created at *created_at* existed at ``as_of`` (always, without ``as_of``)."""
        if self.as_of is None:
            return True
        return created_at is not None and _aware(created_at) <= self.as_of

    def clause(self, column: Any) -> ColumnElement[bool]:
        """The window as a SQL condition on a timestamp *column* (``true()`` when inactive)."""
        parts: list[ColumnElement[bool]] = []
        if self.since is not None:
            parts.append(column >= self.since)
        if self.until is not None:
            parts.append(column < self.until)
        if self.as_of is not None:
            parts.append(column <= self.as_of)
        return and_(true(), *parts)

    def created_clause(self, column: Any) -> ColumnElement[bool]:
        """``column <= as_of`` (``true()`` without ``as_of``): a row that existed at ``as_of``."""
        return true() if self.as_of is None else column <= self.as_of

    def as_dict(self) -> dict[str, str] | None:
        """The bounds that are set, as ISO strings (UTC); None when inactive."""
        if not self.active:
            return None
        bounds = ((SINCE, self.since), (UNTIL, self.until), (AS_OF, self.as_of))
        return {name: value.isoformat() for name, value in bounds if value is not None}

    def echo(self) -> dict[str, Any]:
        """What an answer says about its window: ``window`` (the bounds) and, with ``as_of``,
        ``as_of_semantics``; nothing when inactive."""
        if not self.active:
            return {}
        out: dict[str, Any] = {"window": self.as_dict()}
        if self.semantics:
            out["as_of_semantics"] = self.semantics
        return out

    @property
    def semantics(self) -> str | None:
        """``created_before`` with ``as_of`` (what existed then and still exists), else None."""
        return AS_OF_SEMANTICS if self.as_of is not None else None


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _zone(tz: str | tzinfo | None) -> tzinfo:
    if isinstance(tz, tzinfo):
        return tz
    return recipient_timezone(tz)


def parse_time_bound(
    value: str | date | datetime | None,
    *,
    field: str,
    end_of_day: bool = False,
    tz: str | tzinfo | None = None,
) -> datetime | None:
    """One bound as an aware UTC datetime, or None when *value* is empty.

    A date is the start of that day in *tz* (the next day's start with
    *end_of_day*); a naive date-time is read in *tz*; an aware one keeps its
    offset. ``ValidationError`` (with *field*) when *value* is neither.
    """
    if value is None:
        return None
    zone = _zone(tz)
    try:
        if isinstance(value, datetime):
            moment = value
        elif isinstance(value, date):
            moment = _day_start(value, zone, end_of_day)
        else:
            text = value.strip()
            if not text:
                return None
            if len(text) > MAX_BOUND_CHARS:
                raise ValueError(text)
            moment = _parse_text(text, zone, end_of_day)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=zone)
        return moment.astimezone(UTC)
    except ValueError, OverflowError:
        raise ValidationError(f"{field} is {_FORMAT_HINT}", field=field) from None


def _parse_text(text: str, zone: tzinfo, end_of_day: bool) -> datetime:
    if "T" not in text.upper() and " " not in text:
        return _day_start(date.fromisoformat(text), zone, end_of_day)
    return datetime.fromisoformat(text)


def _day_start(day: date, zone: tzinfo, end_of_day: bool) -> datetime:
    if end_of_day:
        day = day + timedelta(days=1)
    return datetime.combine(day, time.min, tzinfo=zone)


def parse_window(
    since: str | date | datetime | None = None,
    until: str | date | datetime | None = None,
    as_of: str | date | datetime | None = None,
    *,
    tz: str | tzinfo | None = None,
    allow_as_of: bool = True,
) -> TimeWindow:
    """Parse and check the three window parameters; see the module docstring.

    *tz* is the reader's time zone name (``User.timezone``) or a ``tzinfo``;
    an unknown or missing one is UTC. With ``allow_as_of=False`` (a read
    that has no point-in-time view), ``as_of`` is refused.
    """
    window = TimeWindow(
        since=parse_time_bound(since, field=SINCE, tz=tz),
        until=parse_time_bound(until, field=UNTIL, end_of_day=True, tz=tz),
        as_of=parse_time_bound(as_of, field=AS_OF, tz=tz),
    )
    if window.as_of is not None:
        if not allow_as_of:
            raise ValidationError("as_of is not supported here", field=AS_OF)
        if window.since is not None or window.until is not None:
            raise ValidationError("as_of cannot be combined with since or until", field=AS_OF)
    if window.since is not None and window.until is not None and window.since > window.until:
        raise ValidationError("since must not be after until", field=UNTIL)
    return window
