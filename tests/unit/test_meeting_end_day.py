"""A meeting that ends on a later local day names the end's day, in the reader's zone and in the planned one.

A 30-hour meeting from 10:00 on Thursday 10 December to 16:00 on Friday read
"Thu, Dec 10, 2026 10:00–16:00", like a six-hour one. The end's day is now
shown whenever it is not the start's local day, which also covers a meeting
that ends on its own day where it was planned but after midnight for the
reader. Same-day meetings read as before.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from specivo.core.i18n import activate, deactivate, join_date_time
from specivo.core.time_span import end_day, span_end
from specivo.mcp.tools.agenda import _times, _zone_note
from specivo.services.calendar_model import CalendarItem, CalendarWindow
from specivo.web.meeting_view import when_at

pytestmark = pytest.mark.unit

BANGKOK = "Asia/Bangkok"
# 10:00 Thu 10 Dec to 16:00 Fri 11 Dec in Bangkok (30 hours): 03:00 Thu to 09:00 Fri in UTC.
LONG_START = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)
LONG_END = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)
# 22:00 Thu to 02:00 Fri in Bangkok (overnight there): 15:00 to 19:00 on Thu in UTC.
NIGHT_START = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
NIGHT_END = datetime(2026, 12, 10, 19, 0, tzinfo=UTC)


@pytest.fixture
def english() -> Iterator[None]:
    activate("en")
    try:
        yield
    finally:
        deactivate()


@pytest.fixture
def thai() -> Iterator[None]:
    activate("th")
    try:
        yield
    finally:
        deactivate()


# ---------------------------------------------------------------------------
# The reader's line
# ---------------------------------------------------------------------------


def test_a_thirty_hour_meeting_names_its_end_day_for_a_reader_in_its_zone(english) -> None:
    w = when_at(LONG_START, LONG_END, BANGKOK, BANGKOK)
    assert (w.day, w.start, w.end) == ("Thu, Dec 10, 2026", "10:00", "16:00")
    assert w.end_at == "Fri, Dec 11, 16:00"
    assert not w.other_zone and w.planned_end_at == ""


def test_a_thirty_hour_meeting_for_a_utc_reader_names_both_end_days(english) -> None:
    w = when_at(LONG_START, LONG_END, BANGKOK, "UTC")
    assert (w.day, w.start, w.end_at, w.zone) == ("Thu, Dec 10, 2026", "03:00", "Fri, Dec 11, 09:00", "UTC")
    assert w.planned_zone == BANGKOK
    assert w.planned_start_at == "Thu, Dec 10, 2026, 10:00"
    assert w.planned_end_at == "Fri, Dec 11, 16:00"


def test_a_thai_reader_reads_the_end_day_in_thai(thai) -> None:
    w = when_at(LONG_START, LONG_END, BANGKOK, BANGKOK)
    assert w.day == "พฤหัส 10 ธ.ค. 2026"
    assert w.end_at == "ศุกร์ 11 ธ.ค. 16:00"


def test_an_overnight_meeting_names_its_end_day_where_it_crosses_midnight_only(english) -> None:
    bangkok = when_at(NIGHT_START, NIGHT_END, BANGKOK, BANGKOK)
    assert (bangkok.start, bangkok.end_at) == ("22:00", "Fri, Dec 11, 02:00")

    # 15:00-19:00 on one day in UTC; the planned line (Bangkok) still crosses midnight.
    utc = when_at(NIGHT_START, NIGHT_END, BANGKOK, "UTC")
    assert (utc.start, utc.end, utc.end_at) == ("15:00", "19:00", "")
    assert utc.planned_start_at == "Thu, Dec 10, 2026, 22:00"
    assert utc.planned_end_at == "Fri, Dec 11, 02:00"


def test_a_same_day_meeting_becomes_overnight_in_the_readers_zone(english) -> None:
    # 15:00-18:00 UTC is 22:00-01:00 in Bangkok.
    w = when_at(NIGHT_START, datetime(2026, 12, 10, 18, 0, tzinfo=UTC), "UTC", BANGKOK)
    assert (w.start, w.end, w.end_at) == ("22:00", "01:00", "Fri, Dec 11, 01:00")
    # Where it was planned it is a same-day meeting: no day on the planned line.
    assert (w.planned_start, w.planned_end, w.planned_end_at, w.planned_start_at) == ("15:00", "18:00", "", "")


def test_a_same_day_meeting_reads_as_before(english) -> None:
    w = when_at(LONG_START, datetime(2026, 12, 10, 4, 0, tzinfo=UTC), BANGKOK, BANGKOK)
    assert (w.day, w.start, w.end, w.end_at) == ("Thu, Dec 10, 2026", "10:00", "11:00", "")
    utc = when_at(LONG_START, datetime(2026, 12, 10, 4, 0, tzinfo=UTC), BANGKOK, "UTC")
    assert (utc.end_at, utc.planned_start_at, utc.planned_end_at) == ("", "", "")


def test_no_end_has_no_end_day(english) -> None:
    w = when_at(LONG_START, None, BANGKOK, "UTC")
    assert (w.end, w.end_at, w.planned_end_at, w.planned_start_at) == ("", "", "", "")


def test_naive_instants_are_utc(english) -> None:
    w = when_at(LONG_START.replace(tzinfo=None), LONG_END.replace(tzinfo=None), "UTC", "UTC")
    assert w.end_at == "Fri, Dec 11, 09:00"


def test_the_end_day_keeps_its_year_in_another_year(english) -> None:
    w = when_at(datetime(2026, 12, 31, 20, 0, tzinfo=UTC), datetime(2027, 1, 1, 2, 0, tzinfo=UTC), "UTC", "UTC")
    assert w.end_at == "Fri, Jan 1, 2027, 02:00"


# ---------------------------------------------------------------------------
# Helpers the calendar uses
# ---------------------------------------------------------------------------


def test_end_day_is_empty_on_the_start_day() -> None:
    zone = UTC
    assert end_day(LONG_START, None, zone) == ""
    assert end_day(NIGHT_START, NIGHT_END, zone) == ""


def test_span_end_gives_the_time_or_the_day_and_time(english) -> None:
    assert span_end(LONG_START, LONG_END, BANGKOK).text == "Fri, Dec 11, 16:00"
    assert span_end(LONG_START, LONG_END, BANGKOK).other_day
    same = span_end(NIGHT_START, NIGHT_END, "UTC")
    assert (same.text, same.other_day) == ("19:00", False)
    assert span_end(LONG_START, None, "UTC").text == ""


def test_span_end_in_thai_uses_the_thai_time_format(thai) -> None:
    assert span_end(LONG_START, LONG_END, BANGKOK).text == "ศุกร์ 11 ธ.ค. 16:00 น."


def test_join_date_time_follows_the_locale(english) -> None:
    assert join_date_time("Fri, Dec 11", "16:00") == "Fri, Dec 11, 16:00"
    assert join_date_time("ศุกร์ 11 ธ.ค.", "16:00", "th") == "ศุกร์ 11 ธ.ค. 16:00"


# ---------------------------------------------------------------------------
# The agenda tool's text
# ---------------------------------------------------------------------------


def _item(start: datetime, end: datetime) -> CalendarItem:
    return CalendarItem(
        kind="meeting", title="Planning", url="/", project_key="ACME", start=start, end=end, all_day=False
    )


def test_agenda_times_carry_the_end_date_when_it_is_a_later_day() -> None:
    bangkok = ZoneInfo(BANGKOK)
    assert _times(_item(LONG_START, LONG_END), bangkok) == "10:00-2026-12-11T16:00"
    assert _times(_item(NIGHT_START, NIGHT_END), bangkok) == "22:00-2026-12-11T02:00"
    assert _times(_item(NIGHT_START, NIGHT_END), UTC) == "15:00-19:00"


def test_an_end_at_the_next_midnight_stays_on_the_start_day(english) -> None:
    w = when_at(datetime(2026, 12, 3, 23, 30, tzinfo=UTC), datetime(2026, 12, 4, 0, 0, tzinfo=UTC), "UTC", "UTC")
    assert (w.start, w.end, w.end_at) == ("23:30", "00:00", "")
    starts, ends = datetime(2026, 12, 3, 23, 30, tzinfo=UTC), datetime(2026, 12, 4, 0, 0, tzinfo=UTC)
    assert _times(_item(starts, ends), UTC) == "23:30-00:00"
    # Past that midnight the day is named, and it is the real end day, never the day before.
    late = when_at(datetime(2026, 12, 3, 10, 0, tzinfo=UTC), datetime(2026, 12, 5, 0, 0, tzinfo=UTC), "UTC", "UTC")
    assert late.end_at == "Sat, Dec 5, 00:00"


def test_the_end_instant_is_given_for_the_time_element(english) -> None:
    assert when_at(LONG_START, LONG_END, BANGKOK, "UTC").end_iso == "2026-12-11T09:00:00+00:00"
    assert when_at(LONG_START, None, BANGKOK, "UTC").end_iso == ""


def test_agenda_zone_note_gives_the_planned_end_date() -> None:
    item = CalendarItem(
        kind="meeting",
        title="Night deploy",
        url="/",
        project_key="ACME",
        start=NIGHT_START,
        end=NIGHT_END,
        all_day=False,
        timezone=BANGKOK,
    )
    window = CalendarWindow(
        since=datetime(2026, 12, 10, tzinfo=UTC),
        until=datetime(2026, 12, 11, tzinfo=UTC),
        zone=UTC,
        zone_name="UTC",
        today=NIGHT_START.date(),
        now=NIGHT_START,
    )
    assert _zone_note(item, window) == "(UTC; 22:00-2026-12-11T02:00 Asia/Bangkok)"
