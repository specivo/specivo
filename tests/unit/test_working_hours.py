"""The working hours calendar: two sums, by hand-checked tables and one property. Dates are explicit."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from specivo.schemas.working_hours import WorkingHours
from specivo.services.conversation_request_settings import calendar_of, request_rules
from specivo.services.working_hours import DAY_MINUTES, WorkCalendar, add_working_hours, working_hours_between

pytestmark = pytest.mark.unit

BANGKOK = "Asia/Bangkok"
BERLIN = "Europe/Berlin"  # clocks changed on 2026-03-29 (02:00 to 03:00) and 2026-10-25 (03:00 to 02:00)
OFFICE = WorkCalendar(timezone=BANGKOK)
# Thursday 2026-12-10, a holiday, and the Friday after it.
HOLIDAYS = WorkCalendar(timezone=BANGKOK, holidays=frozenset({date(2026, 12, 10)}))
NIGHT = WorkCalendar(timezone=BERLIN, weekdays=frozenset(range(1, 8)), start=0, end=6 * 60)


def local(text: str, zone: str = BANGKOK) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(zone))


def hours(count: float) -> timedelta:
    return timedelta(hours=count)


@pytest.mark.parametrize(
    ("start", "amount", "due"),
    [
        ("2026-12-04T17:00", 4, "2026-12-07T12:00"),  # Friday afternoon to Monday noon
        ("2026-12-07T10:00", 4, "2026-12-07T14:00"),
        ("2026-12-07T06:00", 4, "2026-12-07T13:00"),  # before hours
        ("2026-12-07T20:00", 4, "2026-12-08T13:00"),  # after hours
        ("2026-12-05T12:00", 4, "2026-12-07T13:00"),  # Saturday
        ("2026-12-07T14:00", 4, "2026-12-07T18:00"),  # ends with the day, not on the next one
        ("2026-12-07T14:00", 4.25, "2026-12-08T09:15"),
        ("2026-12-07T09:00", 24, "2026-12-09T15:00"),  # over three days
        ("2026-12-07T09:00", 45, "2026-12-11T18:00"),  # a whole week
        ("2026-12-07T20:00", 0, "2026-12-07T20:00"),
    ],
)
def test_due_times_in_bangkok(start: str, amount: float, due: str) -> None:
    assert add_working_hours(local(start), hours(amount), OFFICE) == local(due)


def test_a_holiday_counts_for_nothing() -> None:
    assert add_working_hours(local("2026-12-10T10:00"), hours(4), HOLIDAYS) == local("2026-12-11T13:00")
    assert add_working_hours(local("2026-12-09T17:00"), hours(4), HOLIDAYS) == local("2026-12-11T12:00")
    assert working_hours_between(local("2026-12-10T00:00"), local("2026-12-11T00:00"), HOLIDAYS) == timedelta(0)


def test_the_day_is_the_teams_not_utcs() -> None:
    """Monday 08:00 in Bangkok is Monday 01:00 UTC; Monday 02:00 there is still Sunday in UTC."""
    early = datetime(2026, 12, 6, 19, 0, tzinfo=UTC)
    assert add_working_hours(early, hours(1), OFFICE) == local("2026-12-07T10:00")
    assert add_working_hours(early, hours(1), WorkCalendar()) == datetime(2026, 12, 7, 10, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("start", "amount", "due"),
    [
        # Over a weekend with a change of the clock: the working days are as long as ever.
        ("2026-03-27T17:00", 4, "2026-03-30T12:00"),
        ("2026-10-23T17:00", 4, "2026-10-26T12:00"),
    ],
)
def test_office_hours_over_a_change_of_the_clock(start: str, amount: float, due: str) -> None:
    calendar = WorkCalendar(timezone=BERLIN)
    assert add_working_hours(local(start, BERLIN), hours(amount), calendar) == local(due, BERLIN)


@pytest.mark.parametrize(("day", "length"), [("2026-03-29", 5), ("2026-10-25", 7), ("2026-06-14", 6)])
def test_a_shift_over_the_change_is_as_long_as_it_really_is(day: str, length: int) -> None:
    midnight = local(f"{day}T00:00", BERLIN)
    ends = local(f"{day}T06:00", BERLIN)
    assert working_hours_between(midnight, ends, NIGHT) == hours(length)
    assert add_working_hours(midnight, hours(length), NIGHT) == ends.astimezone(UTC)


def test_a_shift_the_change_swallows_is_none() -> None:
    skipped = WorkCalendar(timezone=BERLIN, weekdays=frozenset({7}), start=2 * 60, end=3 * 60)
    assert add_working_hours(local("2026-03-28T12:00", BERLIN), hours(1), skipped) == local("2026-04-05T03:00", BERLIN)


def test_a_day_that_ends_at_midnight() -> None:
    always = WorkCalendar(timezone=BANGKOK, weekdays=frozenset(range(1, 8)), start=0, end=DAY_MINUTES)
    assert add_working_hours(local("2026-12-04T17:00"), hours(50), always) == local("2026-12-06T19:00")


def test_over_new_year() -> None:
    """Thursday 2026-12-31, 17:00, to Friday noon; and past a year in which nobody works."""
    assert add_working_hours(local("2026-12-31T17:00"), hours(4), OFFICE) == local("2027-01-01T12:00")
    # 02:00 on 1 January in Bangkok is still 2026 in UTC.
    assert add_working_hours(local("2027-01-01T02:00"), hours(1), OFFICE) == local("2027-01-01T10:00")
    closed = frozenset(date(2027, 1, 1) + timedelta(days=n) for n in range(365))
    calendar = WorkCalendar(timezone=BANGKOK, holidays=closed)
    due = add_working_hours(local("2026-12-31T17:00"), hours(4), calendar)
    assert due == local("2028-01-03T12:00")  # a Monday
    assert working_hours_between(local("2026-12-31T17:00"), due, calendar) == hours(4)


def test_a_shift_that_ends_with_the_year() -> None:
    late = WorkCalendar(timezone=BANGKOK, start=16 * 60, end=DAY_MINUTES)
    assert add_working_hours(local("2026-12-31T16:00"), hours(8), late) == local("2027-01-01T00:00")
    assert add_working_hours(local("2026-12-31T16:00"), hours(9), late) == local("2027-01-01T17:00")


@pytest.mark.parametrize("calendar", [OFFICE, HOLIDAYS, WorkCalendar(timezone=BERLIN), NIGHT])
def test_adding_and_counting_agree(calendar: WorkCalendar) -> None:
    start = datetime(2026, 3, 25, 0, 7, tzinfo=UTC)
    for step in range(60):
        moment = start + timedelta(hours=step * 5, minutes=step)
        for amount in (0, 0.25, 4, 9, 24, 240):
            due = add_working_hours(moment, hours(amount), calendar)
            assert working_hours_between(moment, due, calendar) == hours(amount)
    assert working_hours_between(start, start - timedelta(days=9), calendar) == timedelta(0)


@pytest.mark.parametrize(
    "wrong", [{"weekdays": frozenset()}, {"weekdays": frozenset({0})}, {"start": 600, "end": 600}, {"end": 1441}]
)
def test_a_calendar_without_working_time_is_refused(wrong: dict) -> None:
    with pytest.raises(ValueError, match="working day|weekdays"):
        WorkCalendar(**wrong)


def test_time_does_not_run_backwards() -> None:
    with pytest.raises(ValueError, match="negative"):
        add_working_hours(local("2026-12-07T10:00"), hours(-1), OFFICE)


# ---------------------------------------------------------------------------
# From the settings
# ---------------------------------------------------------------------------


def test_the_default_calendar_is_in_the_instances_time_zone() -> None:
    assert request_rules({}, BANGKOK).calendar == OFFICE
    assert request_rules({"working_hours": {"timezone": BERLIN}}, BANGKOK).calendar == WorkCalendar(timezone=BERLIN)


@pytest.mark.parametrize("broken", [{"weekdays": []}, {"timezone": "Mars/Base"}, "always", 7, {"start": "19:00"}])
def test_unusable_settings_are_the_default(broken: object) -> None:
    assert request_rules({"working_hours": broken}, BANGKOK).calendar == OFFICE


@pytest.mark.parametrize("zone", ["", "Mars/Base", "../etc"])
def test_an_unusable_instance_time_zone_is_utc(zone: str) -> None:
    assert calendar_of(WorkingHours(), zone) == WorkCalendar()
