"""The calendar and its two sums; see the package docstring."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

DAY_MINUTES = 24 * 60
_DAY = timedelta(days=1)
_NONE = timedelta(0)


@dataclass(frozen=True, slots=True)
class WorkCalendar:
    """Work on *weekdays* (ISO: Monday 1 to Sunday 7) from *start* to *end*, minutes after midnight in *timezone*.

    *end* may be :data:`DAY_MINUTES`, midnight at the end of the day.
    """

    timezone: str = "UTC"
    weekdays: frozenset[int] = frozenset({1, 2, 3, 4, 5})
    start: int = 9 * 60
    end: int = 18 * 60
    holidays: frozenset[date] = frozenset()

    def __post_init__(self) -> None:
        if not self.weekdays or not self.weekdays <= set(range(1, 8)):
            raise ValueError("weekdays are 1 (Monday) to 7 (Sunday), at least one")
        if not 0 <= self.start < self.end <= DAY_MINUTES:
            raise ValueError("a working day ends after it starts, on the same day")
        ZoneInfo(self.timezone)  # raises for an unknown one

    def add(self, start: datetime, amount: timedelta) -> datetime:
        return add_working_hours(start, amount, self)


def add_working_hours(start: datetime, hours: timedelta, calendar: WorkCalendar) -> datetime:
    """When *hours* of working time have passed after *start*, in UTC.

    Nothing to wait for ends at *start* itself, also outside working hours; a
    wait that ends with the working day ends then, not on the next morning.
    """
    if hours < _NONE:
        raise ValueError("hours must not be negative")
    if hours == _NONE:
        return start.astimezone(UTC)
    left = hours
    for opens, closes in _shifts(start, calendar):
        if left <= closes - opens:
            return opens + left
        left -= closes - opens
    raise OverflowError("no working time left in the calendar")  # pragma: no cover - the year 9999


def working_hours_between(a: datetime, b: datetime, calendar: WorkCalendar) -> timedelta:
    """The working time from *a* to *b*; none when *b* is not after *a*."""
    total, until = _NONE, b.astimezone(UTC)
    for opens, closes in _shifts(a, calendar):
        if opens >= until:
            break
        total += min(closes, until) - opens
    return total


def _shifts(since: datetime, calendar: WorkCalendar) -> Iterator[tuple[datetime, datetime]]:
    """The working days from *since* on, each from when it opens (*since*, when that is in it) to its end, in UTC."""
    zone = ZoneInfo(calendar.timezone)
    moment = since.astimezone(UTC)
    day = since.astimezone(zone).date()
    while day < date.max:
        if day.isoweekday() in calendar.weekdays and day not in calendar.holidays:
            opens = max(_instant(day, calendar.start, zone), moment)
            closes = _instant(day, calendar.end, zone)
            if opens < closes:  # not over yet, and not a shift the clock change swallowed
                yield opens, closes
        day += _DAY


def _instant(day: date, minutes: int, zone: ZoneInfo) -> datetime:
    """The moment a clock in *zone* shows *minutes* after midnight of *day*.

    Of a time the clock shows twice, the first; for one it skips, as far after the change.
    """
    if minutes == DAY_MINUTES:
        day, minutes = day + _DAY, 0
    return datetime.combine(day, time(minutes // 60, minutes % 60), zone).astimezone(UTC)
