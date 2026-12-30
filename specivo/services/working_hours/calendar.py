"""The calendar and its two sums; see the package docstring."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from calendar import isleap
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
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

    def between(self, start: datetime, end: datetime) -> timedelta:
        return working_hours_between(start, end, self)


def add_working_hours(start: datetime, hours: timedelta, calendar: WorkCalendar) -> datetime:
    """When *hours* of working time have passed after *start*, in UTC.

    Nothing to wait for ends at *start* itself, also outside working hours; a
    wait that ends with the working day ends then, not on the next morning.
    """
    if hours < _NONE:
        raise ValueError("hours must not be negative")
    if hours == _NONE:
        return start.astimezone(UTC)
    year = _local_year(start, calendar)
    left = _year(calendar, year).until(start) + hours
    while left > (total := _year(calendar, year).total):
        left -= total
        year += 1
    return _year(calendar, year).moment(left)


def working_hours_between(a: datetime, b: datetime, calendar: WorkCalendar) -> timedelta:
    """The working time from *a* to *b*; none when *b* is not after *a*."""
    if b <= a:
        return _NONE
    first, last = _local_year(a, calendar), _local_year(b, calendar)
    whole = sum((_year(calendar, year).total for year in range(first, last)), _NONE)
    return whole + _year(calendar, last).until(b) - _year(calendar, first).until(a)


@dataclass(frozen=True, slots=True)
class _Year:
    """The shifts of one local year: when each opens, in UTC, and the year's working time before and after it."""

    opens: tuple[datetime, ...]
    before: tuple[timedelta, ...]
    after: tuple[timedelta, ...]

    @property
    def total(self) -> timedelta:
        return self.after[-1] if self.after else _NONE

    def until(self, moment: datetime) -> timedelta:
        """The working time of the year that has passed at *moment*."""
        i = bisect_right(self.opens, moment) - 1
        return _NONE if i < 0 else min(self.before[i] + (moment - self.opens[i]), self.after[i])

    def moment(self, worked: timedelta) -> datetime:
        """The first moment at which *worked*, more than nothing, has passed."""
        i = bisect_left(self.after, worked)
        return self.opens[i] + (worked - self.before[i])


def _local_year(moment: datetime, calendar: WorkCalendar) -> int:
    return moment.astimezone(ZoneInfo(calendar.timezone)).year


@lru_cache(maxsize=256)
def _year(calendar: WorkCalendar, year: int) -> _Year:
    """Built once, then every sum is a search in it: a project may have thousands of requests."""
    zone = ZoneInfo(calendar.timezone)
    opens: list[datetime] = []
    before: list[timedelta] = []
    after: list[timedelta] = []
    worked = _NONE
    for number in range(366 if isleap(year) else 365):
        day = date(year, 1, 1) + number * _DAY
        if day.isoweekday() not in calendar.weekdays or day in calendar.holidays:
            continue
        begins, ends = _instant(day, calendar.start, zone), _instant(day, calendar.end, zone)
        if begins < ends:  # not a shift the clock change swallowed
            opens.append(begins)
            before.append(worked)
            worked += ends - begins
            after.append(worked)
    return _Year(tuple(opens), tuple(before), tuple(after))


def _instant(day: date, minutes: int, zone: ZoneInfo) -> datetime:
    """The moment a clock in *zone* shows *minutes* after midnight of *day*.

    Of a time the clock shows twice, the first; for one it skips, as far after the change.
    """
    if minutes == DAY_MINUTES:
        day, minutes = day + _DAY, 0
    return datetime.combine(day, time(minutes // 60, minutes % 60), zone).astimezone(UTC)
