"""The end of a timed span as a reader reads it: the end's day is named when it falls on another local day.

A meeting from 10:00 on Thursday to 16:00 on Friday reads "10:00 – Fri, Dec 11, 16:00", not
"10:00–16:00", which looks like a six-hour meeting. The day is compared in the reader's zone, so a
meeting that ends on its own day where it was planned can still end on the next day for the reader.
The end's day leaves out the year when it is the start's year.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo

from specivo.core.i18n import format_date, join_date_time, recipient_timezone


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def end_day(starts: datetime, ends: datetime | None, zone: tzinfo, skeleton: str = "yMMMEd") -> str:
    """The day of *ends* in *zone* (CLDR *skeleton*, its year left out in the start's year); "" on the start's day.

    Naive instants are UTC; "" without an end.
    """
    if ends is None:
        return ""
    start_local = _aware(starts).astimezone(zone)
    end_local = _aware(ends).astimezone(zone)
    if end_local.date() == start_local.date():
        return ""
    if end_local.year == start_local.year:
        skeleton = skeleton.replace("y", "")
    return format_date(end_local, skeleton)


@dataclass(frozen=True, slots=True)
class SpanEnd:
    """The end of a span as text: its time, or its day and time when ``other_day``."""

    text: str
    other_day: bool


def span_end(starts: datetime, ends: datetime | None, tz_name: object, time_skeleton: str = "Hm") -> SpanEnd:
    """*ends* in the zone *tz_name* (a template global): its time, with its day when that is not the start's day."""
    if ends is None:
        return SpanEnd("", other_day=False)
    zone = recipient_timezone(tz_name)
    clock = format_date(_aware(ends).astimezone(zone), time_skeleton)
    day = end_day(starts, ends, zone)
    return SpanEnd(join_date_time(day, clock) if day else clock, other_day=bool(day))
