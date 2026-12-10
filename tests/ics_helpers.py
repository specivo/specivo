"""Reading an ICS feed the way a calendar application does, for the feed tests.

:func:`parse` reads the bytes with the ``icalendar`` parser (a broken
document raises); :func:`expand_dates` expands an all-day event's
``RRULE`` with ``dateutil.rrule`` from the parsed values, removes its
``EXDATE`` days, and returns the days it falls on. The tests compare those
days with the recurrence engine's, never the RRULE text alone.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from dateutil import rrule as dr
from icalendar import Calendar, Event


def parse(body: bytes) -> Calendar:
    """The calendar in *body*; raises on a document a parser cannot read."""
    return Calendar.from_ical(body)


def events(cal: Calendar) -> list[Event]:
    """The calendar's events."""
    return list(cal.walk("VEVENT"))


def by_uid(cal: Calendar) -> dict[str, Event]:
    """The calendar's events by UID."""
    return {str(event.get("uid")): event for event in events(cal)}


def exdates(event: Event) -> set[date]:
    """The days *event* excludes (``EXDATE;VALUE=DATE``)."""
    raw = event.get("exdate")
    if raw is None:
        return set()
    lists = raw if isinstance(raw, list) else [raw]
    out: set[date] = set()
    for item in lists:
        for value in item.dts:
            day = value.dt
            out.add(day.date() if isinstance(day, datetime) else day)
    return out


def expand_dates(event: Event, first: date, last: date) -> list[date]:
    """The days in ``[first, last]`` an all-day recurring *event* falls on, as a calendar application expands it."""
    start = event.decoded("dtstart")
    assert isinstance(start, date) and not isinstance(start, datetime), "an all-day event starts on a DATE"
    rule_text = event.get("rrule").to_ical().decode()
    rule = dr.rrulestr(f"RRULE:{rule_text}", dtstart=datetime.combine(start, datetime.min.time()))
    excluded = exdates(event)
    lo = datetime.combine(first, datetime.min.time())
    hi = datetime.combine(last, datetime.min.time()) + timedelta(days=1) - timedelta(microseconds=1)
    return [moment.date() for moment in rule.between(lo, hi, inc=True) if moment.date() not in excluded]
