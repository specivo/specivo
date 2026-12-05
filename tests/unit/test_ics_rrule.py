"""A recurrence rule as an iCalendar RRULE: each field, the fallback decision, and the expanded dates.

Every export is written into a real event, serialized, parsed back with the
``icalendar`` parser and expanded with ``dateutil.rrule`` (as a calendar
application would); the days must equal the engine's days for the same
pattern. Zones: ``Asia/Bangkok`` and ``Europe/Berlin`` across the clock change
of 28 March 2027. "Now" is always an explicit date.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from icalendar import Calendar, Event

from specivo.services.ics_rrule import (
    FALLBACK_FLEXIBLE,
    FALLBACK_RAW,
    FALLBACK_WORKING_DAYS,
    UnsupportedRuleError,
    export_rule,
    fallback_reason,
    parse_raw,
    rule_parts,
)
from specivo.services.recurrence import RecurrenceSpec, expand_occurrences, spec_from_mapping
from tests.ics_helpers import expand_dates

pytestmark = pytest.mark.unit

BANGKOK = ZoneInfo("Asia/Bangkok")
BERLIN = ZoneInfo("Europe/Berlin")
#: "Now" of the DST tests: four weeks before Berlin moves its clocks on 28 March 2027.
NOW = datetime(2027, 3, 1, 12, 0, tzinfo=UTC)
DAYS = 90


def spec(**fields: object) -> RecurrenceSpec:
    base: dict[str, object] = {
        "freq": "weekly",
        "dtstart": datetime(2026, 11, 30, 6, 0, tzinfo=BANGKOK),
        "timezone": "Asia/Bangkok",
    }
    return spec_from_mapping({**base, **fields})


def rrule_text(parts: dict) -> str:
    event = Event()
    event.add("rrule", parts)
    return event.get("rrule").to_ical().decode()


# ---------------------------------------------------------------------------
# Mapping of each field
# ---------------------------------------------------------------------------


def test_weekly_on_mondays_is_the_plain_rule() -> None:
    assert rrule_text(rule_parts(spec(byday=["MO"])).parts) == "FREQ=WEEKLY;BYDAY=MO"


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"freq": "daily"}, "FREQ=DAILY"),
        ({"freq": "daily", "interval": 3}, "FREQ=DAILY;INTERVAL=3"),
        ({"byday": ["mo", "we"]}, "FREQ=WEEKLY;BYDAY=MO,WE"),
        ({"freq": "monthly", "byday": ["1MO", "-1FR"]}, "FREQ=MONTHLY;BYDAY=1MO,-1FR"),
        ({"freq": "monthly", "bymonthday": [1, 15, -1]}, "FREQ=MONTHLY;BYMONTHDAY=1,15,-1"),
        ({"freq": "yearly", "bymonth": [3, 9]}, "FREQ=YEARLY;BYMONTH=3,9"),
        (
            {"freq": "monthly", "byday": ["MO", "TU", "WE", "TH", "FR"], "bysetpos": [-1]},
            "FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1",
        ),
    ],
)
def test_each_field_maps_to_its_rule_part(fields: dict, expected: str) -> None:
    assert rrule_text(rule_parts(spec(**fields)).parts) == expected


def test_count_and_until_are_kept_aside_for_the_end() -> None:
    counted = rule_parts(spec(count=5))
    assert (counted.count, counted.until) == (5, None)
    ending = rule_parts(spec(until=datetime(2027, 1, 31, 23, 0, tzinfo=UTC)))
    # until is read as wall-clock time in the pattern's zone: 06:00 on 1 February in Bangkok.
    assert ending.until == datetime(2027, 2, 1, 6, 0)
    assert "UNTIL" not in ending.parts and "COUNT" not in ending.parts


# ---------------------------------------------------------------------------
# Fallback decision
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("adjustment", ["next", "previous", "nearest"])
def test_working_day_adjustment_falls_back(adjustment: str) -> None:
    assert fallback_reason(spec(working_day_adjustment=adjustment)) == FALLBACK_WORKING_DAYS


def test_a_holiday_calendar_alone_does_not_fall_back() -> None:
    assert fallback_reason(spec(holiday_calendar=["2026-12-07"], working_day_adjustment="none")) is None


def test_a_flexible_anchor_falls_back() -> None:
    assert fallback_reason(spec(), anchor_mode="flexible") == FALLBACK_FLEXIBLE


@pytest.mark.parametrize(
    "raw",
    [
        "FREQ=WEEKLY;BYDAY=MO;BYHOUR=9",
        "FREQ=HOURLY",
        "FREQ=WEEKLY;COUNT=3;UNTIL=20270101",
        "FREQ=WEEKLY;UNTIL=20270101T000000Z",
        "FREQ=WEEKLY;BYDAY=XX",
        "FREQ=WEEKLY\nRRULE:FREQ=DAILY",
        "FREQ=WEEKLY;INTERVAL=0",
        "FREQ=WEEKLY;BYDAY=1MO",
        "FREQ=MONTHLY;BYDAY=0MO",
        "FREQ=YEARLY;BYDAY=60FR",
    ],
)
def test_a_raw_rule_outside_the_subset_falls_back(raw: str) -> None:
    assert fallback_reason(spec(rrule_raw=raw)) == FALLBACK_RAW
    with pytest.raises(UnsupportedRuleError):
        parse_raw(raw)


def test_a_raw_rule_in_the_subset_is_mapped() -> None:
    parsed = parse_raw("RRULE:FREQ=MONTHLY;INTERVAL=2;BYDAY=-1FR;WKST=SU;COUNT=4")
    assert parsed.count == 4
    assert rrule_text(parsed.parts) == "FREQ=MONTHLY;INTERVAL=2;BYDAY=-1FR;WKST=SU"
    assert fallback_reason(spec(rrule_raw="FREQ=WEEKLY;BYDAY=MO")) is None


# ---------------------------------------------------------------------------
# Exported dates equal the engine's
# ---------------------------------------------------------------------------


def engine_days(rule: RecurrenceSpec, start: datetime, end: datetime, skips=(), taken=()) -> list[date]:
    zone = ZoneInfo(rule.timezone)
    done = set(taken)
    return [o.astimezone(zone).date() for o in expand_occurrences(rule, start, end, skips) if o not in done]


def feed_days(rule: RecurrenceSpec, start: datetime, end: datetime, skips=(), taken=()) -> list[date]:
    """Export, write into an event, serialize, parse, and expand like a calendar application."""
    export = export_rule(rule, start, end, skipped=skips, taken=taken)
    assert export is not None
    first, excluded = export.dates()
    event = Event()
    event.add("uid", "pattern-1@example.test")
    event.add("dtstart", first)
    event.add("rrule", export.rrule)
    if excluded:
        event.add("exdate", list(excluded))
    cal = Calendar()
    cal.add("version", "2.0")
    cal.add("prodid", "-//test//EN")
    cal.add_component(event)
    (parsed,) = Calendar.from_ical(cal.to_ical()).walk("VEVENT")
    zone = ZoneInfo(rule.timezone)
    return expand_dates(parsed, start.astimezone(zone).date(), end.astimezone(zone).date())


def occurrences(rule: RecurrenceSpec, start: datetime, end: datetime) -> list[datetime]:
    return expand_occurrences(rule, start, end)


CASES = {
    "bangkok_weekly_monday": {"byday": ["MO"]},
    "bangkok_every_other_week": {"byday": ["MO", "TH"], "interval": 2},
    "bangkok_last_workday_of_month": {"freq": "monthly", "byday": ["MO", "TU", "WE", "TH", "FR"], "bysetpos": [-1]},
    "bangkok_first_monday_quarterly": {"freq": "monthly", "byday": ["1MO"], "interval": 3},
    "bangkok_mid_and_end_of_month": {"freq": "monthly", "bymonthday": [15, -1]},
    "bangkok_yearly_in_march": {"freq": "yearly", "bymonth": [3], "bymonthday": [10]},
    "bangkok_daily_count": {"freq": "daily", "count": 120},
    "bangkok_raw_last_friday_count": {"rrule_raw": "FREQ=MONTHLY;BYDAY=-1FR;COUNT=6"},
    "bangkok_raw_until_date": {"rrule_raw": "FREQ=WEEKLY;INTERVAL=2;BYDAY=TU,TH;UNTIL=20270415"},
    "berlin_weekly_late_evening": {
        "byday": ["SU", "MO"],
        "dtstart": datetime(2027, 1, 3, 23, 30, tzinfo=BERLIN),
        "timezone": "Europe/Berlin",
    },
    "berlin_daily_at_two_thirty": {
        # 02:30 does not exist on 28 March 2027 in Berlin: the engine moves it to 03:30, the same day.
        "freq": "daily",
        "dtstart": datetime(2027, 2, 1, 2, 30, tzinfo=BERLIN),
        "timezone": "Europe/Berlin",
    },
    "berlin_until": {
        "byday": ["TU"],
        "dtstart": datetime(2027, 1, 5, 9, 0, tzinfo=BERLIN),
        "timezone": "Europe/Berlin",
        # 08:00 local on 13 April: before the 09:00 occurrence, so 13 April is not kept.
        "until": datetime(2027, 4, 13, 8, 0, tzinfo=BERLIN),
    },
}


def day_end(rule: RecurrenceSpec, instant: datetime) -> datetime:
    """The last moment of *instant*'s day in the rule's zone: all-day dates and instants then cover the same span."""
    zone = ZoneInfo(rule.timezone)
    next_day = instant.astimezone(zone).date() + timedelta(days=1)
    return datetime.combine(next_day, time(), zone) - timedelta(microseconds=1)


@pytest.mark.parametrize("name", sorted(CASES))
def test_feed_dates_equal_the_engine_dates_over_ninety_days(name: str) -> None:
    rule = spec(**CASES[name])
    end = day_end(rule, NOW + timedelta(days=DAYS))
    expected = engine_days(rule, NOW, end)
    assert expected, "the case must have occurrences in the window"
    assert feed_days(rule, NOW, end) == expected


def test_the_berlin_until_case_stops_before_the_last_tuesday() -> None:
    rule = spec(**CASES["berlin_until"])
    days = feed_days(rule, NOW, NOW + timedelta(days=DAYS))
    assert days[-1] == date(2027, 4, 6)


def test_skips_become_exdates_and_do_not_shorten_a_count() -> None:
    rule = spec(byday=["MO"], count=20)
    end = NOW + timedelta(days=DAYS)
    every = occurrences(rule, NOW, end)
    skips = [every[1], every[4]]
    expected = engine_days(rule, NOW, end, skips)
    assert feed_days(rule, NOW, end, skips) == expected
    # The engine's count passes over skipped occurrences, so the series ends two weeks later than 20 Mondays.
    assert expected[-1] == every[-1].astimezone(BANGKOK).date() + timedelta(weeks=2)


def test_the_event_starts_at_the_first_occurrence_not_yet_generated() -> None:
    rule = spec(byday=["MO"])
    end = NOW + timedelta(days=DAYS)
    every = occurrences(rule, NOW, end)
    taken = [every[0], every[1], every[5]]
    export = export_rule(rule, NOW, end, taken=taken)
    assert export is not None
    first, excluded = export.dates()
    assert first == every[2].astimezone(BANGKOK).date()
    assert excluded == (every[5].astimezone(BANGKOK).date(),)
    assert feed_days(rule, NOW, end, taken=taken) == engine_days(rule, NOW, end, taken=taken)


def test_nothing_left_answers_none() -> None:
    rule = spec(byday=["MO"], until=datetime(2027, 2, 1, tzinfo=UTC))
    assert export_rule(rule, NOW, NOW + timedelta(days=DAYS)) is None


def test_a_timed_export_ends_in_utc_with_zoned_times() -> None:
    rule = spec(byday=["MO"], count=3, dtstart=datetime(2027, 3, 1, 9, 0, tzinfo=BERLIN), timezone="Europe/Berlin")
    export = export_rule(rule, NOW - timedelta(days=1), NOW + timedelta(days=DAYS), all_day=False)
    assert export is not None
    start, _excluded = export.local_times()
    assert start == datetime(2027, 3, 1, 9, 0, tzinfo=BERLIN)
    # The third Monday is 15 March, still winter time (UTC+1).
    assert export.rrule["UNTIL"] == [datetime(2027, 3, 15, 8, 0, tzinfo=UTC)]
