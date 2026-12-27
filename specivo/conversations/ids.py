"""UUID v7 ids built from a row's own time, and the month bounds of the tables partitioned by them.

A UUID version 7 starts with a 48-bit Unix time in milliseconds, so ids sort
by time and a calendar month is a range of ids. The passage tables of
``conv`` are partitioned by kind and then by that range, one partition per
month (``<table>_<kind>_<yyyy>_<mm>``), plus a default partition per kind for
rows outside the prepared months.

- :func:`uuid7_at` builds the id of a row from the time it belongs to (a
  passage's ``occurred_at``), not from the time it is stored, so a backfilled
  message lands in its own month. Its other 74 bits are random.
- :func:`month_lower_bound` is the smallest id of a month: the month's first
  instant in UTC, every other bit zero. The upper bound of a month is the
  lower bound of the next one (``FOR VALUES FROM (lower) TO (upper)``).
- :func:`month_of` gives back the month an id belongs to.

Months are calendar months in UTC, whatever the zone of the time given.
Everything here is pure.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, date, datetime, timedelta

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_VERSION = 0x7
_VARIANT = 0b10
_MAX_MS = (1 << 48) - 1


def _ms(at: datetime) -> int:
    if at.tzinfo is None:
        raise ValueError("a UUID v7 time must be timezone-aware")
    value = (at - _EPOCH) // timedelta(milliseconds=1)  # integer arithmetic: no float rounding at month starts
    if not 0 <= value <= _MAX_MS:
        raise ValueError("the time is outside the range a UUID v7 holds")
    return value


def uuid7_at(at: datetime) -> uuid.UUID:
    """A new UUID v7 whose timestamp is *at* (to the millisecond); the rest is random."""
    rand = int.from_bytes(os.urandom(10), "big")
    rand_a = rand >> 68  # 12 bits
    rand_b = rand & ((1 << 62) - 1)  # 62 bits
    value = (_ms(at) << 80) | (_VERSION << 76) | (rand_a << 64) | (_VARIANT << 62) | rand_b
    return uuid.UUID(int=value)


def timestamp_of(value: uuid.UUID) -> datetime:
    """The time (UTC, to the millisecond) a UUID v7 was built from."""
    return _EPOCH + timedelta(milliseconds=value.int >> 80)


def month_start(at: datetime | date) -> date:
    """The first day of the UTC calendar month of *at* (a date is taken as it is)."""
    if isinstance(at, datetime):
        if at.tzinfo is None:
            raise ValueError("the time must be timezone-aware")
        at = at.astimezone(UTC).date()
    return at.replace(day=1)


def add_months(month: date, count: int) -> date:
    """The first day of the month *count* months after *month* (before it, for a negative count)."""
    index = month.year * 12 + month.month - 1 + count
    return date(index // 12, index % 12 + 1, 1)


def id_lower_bound(at: datetime) -> uuid.UUID:
    """The smallest UUID v7 of the millisecond *at*, all other bits zero."""
    return uuid.UUID(int=_ms(at) << 80)


def month_lower_bound(month: date) -> uuid.UUID:
    """The smallest UUID v7 of *month* (any day of it): the month's first instant in UTC, all other bits zero."""
    first = month_start(month)
    return id_lower_bound(datetime(first.year, first.month, 1, tzinfo=UTC))


def month_bounds(month: date) -> tuple[uuid.UUID, uuid.UUID]:
    """``(lower, upper)`` of *month*: every id of the month is ``>= lower`` and ``< upper``."""
    first = month_start(month)
    return month_lower_bound(first), month_lower_bound(add_months(first, 1))


def month_of(value: uuid.UUID) -> date:
    """The UTC calendar month (its first day) a UUID v7 belongs to."""
    return month_start(timestamp_of(value))


def partition_name(table: str, kind: str, month: date) -> str:
    """The name of the month partition of *table* for *kind*: ``passages_meeting_2026_12``."""
    return f"{table}_{kind}_{month.year:04d}_{month.month:02d}"


def default_partition_name(table: str, kind: str) -> str:
    """The name of the default partition of *table* for *kind*: ``passages_meeting_default``."""
    return f"{table}_{kind}_default"


def kind_partition_name(table: str, kind: str) -> str:
    """The name of the partition of *table* that holds *kind* (itself partitioned by month)."""
    return f"{table}_{kind}"
