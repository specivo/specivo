"""The month and week grids' layout (:mod:`specivo.web.calendar_grid`) and the week start.

The week start is :mod:`specivo.services.week_start`.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from specivo.services.calendar_model import ISSUE_DUE, ISSUE_SPAN, ISSUE_START, SPRINT, CalendarItem
from specivo.services.week_start import (
    MONDAY,
    PREFERENCE_KEY,
    SATURDAY,
    SUNDAY,
    first_weekday,
    language_week_start,
    week_start_preference,
)
from specivo.web.calendar_grid import (
    MONTH_LANES,
    TIMED_LANES,
    WEEK_LANES,
    TimedMore,
    build_month,
    build_week,
    grid_items,
    hour_labels,
    layout_row,
    month_matrix,
    wanted_kinds,
    week_days,
    week_start,
    weekday_names,
)

pytestmark = pytest.mark.unit

BANGKOK = ZoneInfo("Asia/Bangkok")


def item(title: str, start: date | datetime, end: date | datetime | None = None, *, kind: str = ISSUE_DUE, **kw):
    return CalendarItem(kind=kind, title=title, url=f"/x/{title}", project_key="ACME", start=start, end=end, **kw)


def cell(rows, day: date):
    return next(c for row in rows for c in row.days if c.day == day)


# ---------------------------------------------------------------------------
# Days
# ---------------------------------------------------------------------------


def test_week_start_follows_the_first_weekday() -> None:
    thursday = date(2026, 12, 3)
    assert week_start(thursday, MONDAY) == date(2026, 11, 30)
    assert week_start(thursday, SUNDAY) == date(2026, 11, 29)
    assert week_start(thursday, SATURDAY) == date(2026, 11, 28)
    assert week_start(date(2026, 11, 29), SUNDAY) == date(2026, 11, 29)
    assert week_days(thursday, MONDAY)[-1] == date(2026, 12, 6)


@pytest.mark.parametrize(
    ("year", "month", "first", "weeks", "lead", "tail"),
    [
        # February 2026 starts on a Sunday and has 28 days: exactly four Sunday weeks.
        (2026, 2, SUNDAY, 4, date(2026, 2, 1), date(2026, 2, 28)),
        # The same month with Monday weeks: five rows, from 26 January to 1 March.
        (2026, 2, MONDAY, 5, date(2026, 1, 26), date(2026, 3, 1)),
        # December 2026 (starts on a Tuesday): five Monday rows.
        (2026, 12, MONDAY, 5, date(2026, 11, 30), date(2027, 1, 3)),
        # August 2026 starts on a Saturday and has 31 days: six Monday rows.
        (2026, 8, MONDAY, 6, date(2026, 7, 27), date(2026, 9, 6)),
        # February 2028, a leap year: 29 days from a Tuesday, five rows, 29 Feb inside.
        (2028, 2, MONDAY, 5, date(2028, 1, 31), date(2028, 3, 5)),
        (2028, 2, SUNDAY, 5, date(2028, 1, 30), date(2028, 3, 4)),
    ],
)
def test_month_matrix(year: int, month: int, first: int, weeks: int, lead: date, tail: date) -> None:
    rows = month_matrix(year, month, first)
    assert len(rows) == weeks
    assert all(len(row) == 7 for row in rows)
    assert rows[0][0] == lead and rows[-1][-1] == tail
    assert rows[0][0].weekday() == first
    flat = [day for row in rows for day in row]
    assert flat == [lead + timedelta(days=n) for n in range(7 * weeks)]


def test_february_2028_holds_the_leap_day() -> None:
    days = [day for row in month_matrix(2028, 2, MONDAY) for day in row if day.month == 2]
    assert len(days) == 29 and days[-1] == date(2028, 2, 29)


# ---------------------------------------------------------------------------
# Week start
# ---------------------------------------------------------------------------


def test_language_week_start_uses_the_likely_region() -> None:
    assert language_week_start("en") == SUNDAY  # en-US
    assert language_week_start("en-US") == SUNDAY
    assert language_week_start("en_GB") == MONDAY
    assert language_week_start("fr") == MONDAY
    assert language_week_start("th") == SUNDAY
    assert language_week_start("") == MONDAY
    assert language_week_start("not a locale") == MONDAY


def test_the_preference_overrides_the_language() -> None:
    # Storing the preference is covered in tests/services/test_user_preferences.py.
    assert first_weekday(SimpleNamespace(language="en", preferences={})) == SUNDAY
    user = SimpleNamespace(language="en", preferences={PREFERENCE_KEY: "monday"})
    assert first_weekday(user) == MONDAY and week_start_preference(user) == "monday"
    french = SimpleNamespace(language="fr", preferences={"avatar_color": "#123456", PREFERENCE_KEY: "saturday"})
    assert first_weekday(french) == SATURDAY
    french.preferences = {"avatar_color": "#123456"}
    assert first_weekday(french) == MONDAY and week_start_preference(french) == ""
    assert week_start_preference(SimpleNamespace(preferences={PREFERENCE_KEY: "nonsense"})) == ""


def test_weekday_names_start_on_the_first_weekday() -> None:
    names = weekday_names(SUNDAY, "en")
    assert [n.short for n in names] == ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
    assert names[1].wide == "Monday" and names[1].narrow == "M"
    assert weekday_names(MONDAY, "xx-unknown")[0].wide == "Monday"


# ---------------------------------------------------------------------------
# Spans and lanes
# ---------------------------------------------------------------------------


def test_grid_reads_spans_when_start_and_due_are_shown() -> None:
    assert wanted_kinds([ISSUE_DUE, ISSUE_START, SPRINT]) == (ISSUE_DUE, ISSUE_START, SPRINT, ISSUE_SPAN)
    assert wanted_kinds([ISSUE_DUE, SPRINT]) == (ISSUE_DUE, SPRINT)


def test_a_multi_day_span_replaces_its_start_and_due_items() -> None:
    start = item("Payment retries", date(2026, 12, 4), kind=ISSUE_START, source_id=1)
    due = item("Payment retries", date(2026, 12, 9), source_id=1)
    span = item("Payment retries", date(2026, 12, 4), date(2026, 12, 9), kind=ISSUE_SPAN, source_id=1)
    one_day_due = item("Same day", date(2026, 12, 5), source_id=2)
    one_day_span = item("Same day", date(2026, 12, 5), date(2026, 12, 5), kind=ISSUE_SPAN, source_id=2)
    other = item("Other", date(2026, 12, 9), source_id=3)
    assert grid_items([start, due, span, one_day_due, one_day_span, other]) == [span, one_day_due, other]


def test_a_sprint_is_one_bar_per_week_row() -> None:
    sprint = item("Sprint 13", date(2026, 12, 1), date(2026, 12, 14), kind=SPRINT)
    rows = build_month([sprint], UTC, date(2026, 12, 1), MONDAY)
    heads = [(c.day, s.span) for row in rows for c in row.days for s in c.slots if s is not None and s.head]
    # Monday weeks: 1-6 Dec (6 days from Tuesday), 7-13 Dec (all 7), 14 Dec (1).
    assert heads == [(date(2026, 12, 1), 6), (date(2026, 12, 7), 7), (date(2026, 12, 14), 1)]
    first = cell(rows, date(2026, 12, 1)).slots[0]
    assert first.starts and not first.ends
    last = cell(rows, date(2026, 12, 14)).slots[0]
    assert last.ends and not last.starts and last.head
    middle = cell(rows, date(2026, 12, 7)).slots[0]
    assert not middle.starts and not middle.ends
    assert all(sprint in cell(rows, date(2026, 12, d)).items for d in range(1, 15))
    assert sprint not in cell(rows, date(2026, 12, 15)).items


def test_a_span_keeps_its_lane_across_the_row() -> None:
    days = week_days(date(2026, 12, 7), MONDAY)
    one = item("One day", date(2026, 12, 8))
    bar = item("Long", date(2026, 12, 7), date(2026, 12, 10), kind=SPRINT)
    row = layout_row(days, [(one, date(2026, 12, 8), date(2026, 12, 8)), (bar, date(2026, 12, 7), date(2026, 12, 10))])
    lanes = [[s.item.title if s else None for s in c.slots] for c in row.days]
    # Longest first from the earliest start: the bar is lane 0 on all four days, the one-day item lane 1.
    assert [lane[0] for lane in lanes[:4]] == ["Long"] * 4
    assert lanes[1][1] == "One day" and lanes[0][1] is None
    assert row.days[4].slots == [None, None]


def test_five_items_on_a_day_show_three_and_two_more() -> None:
    day = date(2026, 12, 10)
    items = [item(f"Item {n}", day) for n in range(5)]
    rows = build_month(items, UTC, day, MONDAY)
    found = cell(rows, day)
    assert found.count == 5 and len(found.slots) == MONTH_LANES == 3
    assert [s.item.title for s in found.slots] == ["Item 0", "Item 1", "Item 2"]
    assert found.more == 2
    assert [i.title for i in found.items] == [f"Item {n}" for n in range(5)]
    # The other days of that row draw three empty lanes and have nothing more.
    assert cell(rows, date(2026, 12, 9)).slots == [None, None, None] and cell(rows, date(2026, 12, 9)).more == 0


def test_a_hidden_lane_of_a_span_counts_in_more_on_each_of_its_days() -> None:
    day = date(2026, 12, 9)
    singles = [item(f"Single {n}", day) for n in range(3)]
    bar = item("Late bar", date(2026, 12, 9), date(2026, 12, 9), kind=SPRINT)
    rows = build_month([*singles, bar], UTC, day, MONDAY)
    assert cell(rows, day).more == 1


def test_many_overlapping_spans_draw_a_bounded_number_of_bars() -> None:
    # 2,000 spans over the whole grid: each cell draws its capped lanes, the rest is "+N more".
    first, last = date(2026, 11, 30), date(2027, 1, 3)
    spans = [item(f"Span {n}", first, last, kind=SPRINT, source_id=n) for n in range(2000)]
    rows = build_month(spans, UTC, date(2026, 12, 15), MONDAY)
    month_cells = [c for row in rows for c in row.days]
    assert all(len(c.slots) == MONTH_LANES and c.more == 2000 - MONTH_LANES for c in month_cells)
    week = build_week(spans, UTC, date(2026, 12, 15), MONDAY)
    assert all(len(c.slots) == WEEK_LANES == 12 and c.more == 2000 - WEEK_LANES for c in week.row.days)
    assert all(c.count == 2000 for c in week.row.days)


def test_a_week_column_counts_the_lanes_it_hides_as_more() -> None:
    day = date(2026, 12, 10)
    items = [item(f"Item {n}", day) for n in range(WEEK_LANES + 2)]
    found = next(c for c in build_week(items, UTC, day, MONDAY).row.days if c.day == day)
    assert len(found.slots) == WEEK_LANES and found.more == 2
    assert [s.item.title for s in found.slots] == [f"Item {n}" for n in range(WEEK_LANES)]
    # A short week keeps only the lanes it uses.
    assert len(build_week(items[:2], UTC, day, MONDAY).row.days[0].slots) == 2


def test_month_marks_days_of_other_months() -> None:
    rows = build_month([], UTC, date(2026, 12, 15), MONDAY)
    assert not cell(rows, date(2026, 11, 30)).in_month
    assert cell(rows, date(2026, 12, 1)).in_month
    assert not cell(rows, date(2027, 1, 3)).in_month


def test_an_item_on_the_month_boundary_lands_in_the_leading_days() -> None:
    late_november = item("Close the books", date(2026, 11, 30))
    rows = build_month([late_november], UTC, date(2026, 12, 1), MONDAY)
    assert cell(rows, date(2026, 11, 30)).items == [late_november]
    # Sunday weeks: 30 Nov is in the first row too (29 Nov - 5 Dec).
    rows = build_month([late_november], UTC, date(2026, 12, 1), SUNDAY)
    assert rows[0].days[0].day == date(2026, 11, 29) and cell(rows, date(2026, 11, 30)).items


def test_all_day_items_keep_their_date_in_every_time_zone() -> None:
    due = item("Due on the fourth", date(2026, 12, 4))
    for zone in (UTC, BANGKOK, ZoneInfo("America/Los_Angeles")):
        rows = build_month([due], zone, date(2026, 12, 4), MONDAY)
        assert cell(rows, date(2026, 12, 4)).items == [due]


# ---------------------------------------------------------------------------
# Timed items (meetings) in the week
# ---------------------------------------------------------------------------


def test_week_without_timed_items_has_no_hour_grid() -> None:
    week = build_week([item("Due", date(2026, 12, 4))], UTC, date(2026, 12, 3), MONDAY)
    assert not week.timed and week.hours == [] and week.slots == 0
    assert [c.day for c in week.row.days][0] == date(2026, 11, 30)


def test_timed_items_go_to_the_hour_grid_on_the_readers_day() -> None:
    # 03:00-03:45 UTC on 3 Dec is 10:00-10:45 in Bangkok.
    meeting = item(
        "Planning",
        datetime(2026, 12, 3, 3, 0, tzinfo=UTC),
        datetime(2026, 12, 3, 3, 45, tzinfo=UTC),
        kind="meeting",
        all_day=False,
    )
    other = item(
        "Review",
        datetime(2026, 12, 3, 3, 30, tzinfo=UTC),
        datetime(2026, 12, 3, 5, 0, tzinfo=UTC),
        kind="meeting",
        all_day=False,
    )
    due = item("Due", date(2026, 12, 3))
    week = build_week([due, meeting, other], BANGKOK, date(2026, 12, 3), MONDAY)
    assert week.hours == [10, 11] and week.slots == 4
    thursday = next(c for c in week.row.days if c.day == date(2026, 12, 3))
    assert [s.item for s in thursday.slots if s] == [due]  # the lanes hold the all-day item only
    assert [i.title for i in thursday.items] == ["Planning", "Review", "Due"]
    planning, review = thursday.timed
    assert (planning.row, planning.rows, planning.lane, planning.lanes) == (1, 2, 0, 2)
    assert (review.row, review.rows, review.lane, review.lanes) == (2, 3, 1, 2)
    # A UTC reader sees both meetings on the same day, at 03:00 to 05:00.
    utc_week = build_week([meeting, other], UTC, date(2026, 12, 3), MONDAY)
    assert utc_week.hours == [3, 4]


def test_timed_items_across_a_clock_change_keep_their_wall_time() -> None:
    # Clocks go back in Paris on 25 Oct 2026; a 09:00 meeting that Sunday is 08:00 UTC.
    paris = ZoneInfo("Europe/Paris")
    meeting = item(
        "Sunday sync",
        datetime(2026, 10, 25, 8, 0, tzinfo=UTC),
        datetime(2026, 10, 25, 9, 0, tzinfo=UTC),
        kind="meeting",
        all_day=False,
    )
    week = build_week([meeting], paris, date(2026, 10, 25), MONDAY)
    assert week.hours == [9]
    sunday = week.row.days[-1]
    assert sunday.day == date(2026, 10, 25) and sunday.timed[0].row == 1 and sunday.timed[0].rows == 2


def test_month_lists_timed_items_on_their_start_day() -> None:
    meeting = item(
        "Late call",
        datetime(2026, 12, 31, 18, 0, tzinfo=UTC),
        datetime(2026, 12, 31, 19, 0, tzinfo=UTC),
        kind="meeting",
        all_day=False,
    )
    # 18:00 UTC on 31 Dec is already 1 Jan in Bangkok.
    assert cell(build_month([meeting], UTC, date(2026, 12, 1), MONDAY), date(2026, 12, 31)).items == [meeting]
    assert cell(build_month([meeting], BANGKOK, date(2026, 12, 1), MONDAY), date(2027, 1, 1)).items == [meeting]


def test_stored_preferences_that_are_not_an_object_follow_the_language():
    user = SimpleNamespace(language="fr", preferences=["broken"])
    assert week_start_preference(user) == "" and first_weekday(user) == MONDAY
    user.preferences = {"calendar_week_start": ["sunday"]}
    assert week_start_preference(user) == ""


def test_a_due_date_before_the_start_keeps_both_days() -> None:
    # Old or imported data: due 8 Dec, start 10 Dec. No bar; the issue shows on both days.
    start = item("Backwards", date(2026, 12, 10), kind=ISSUE_START, source_id=1)
    due = item("Backwards", date(2026, 12, 8), source_id=1)
    span = item("Backwards", date(2026, 12, 10), date(2026, 12, 8), kind=ISSUE_SPAN, source_id=1)
    assert grid_items([start, due, span]) == [start, due]
    rows = build_month([start, due, span], UTC, date(2026, 12, 1), MONDAY)
    assert cell(rows, date(2026, 12, 8)).items == [due] and cell(rows, date(2026, 12, 10)).items == [start]


def test_a_timed_item_late_at_night_ends_the_grid_at_midnight() -> None:
    late = item("Late deploy", datetime(2026, 12, 3, 23, 50, tzinfo=UTC), kind="meeting", all_day=False)
    week = build_week([late], UTC, date(2026, 12, 3), MONDAY)
    assert week.hours == [23]


def test_a_timed_item_from_before_the_week_shows_on_its_first_day() -> None:
    # Sunday 23:00 to Monday 02:00, in a week that starts on Monday 7 Dec.
    overnight = item(
        "Overnight migration",
        datetime(2026, 12, 6, 23, 0, tzinfo=UTC),
        datetime(2026, 12, 7, 2, 0, tzinfo=UTC),
        kind="meeting",
        all_day=False,
    )
    week = build_week([overnight], UTC, date(2026, 12, 7), MONDAY)
    monday = week.row.days[0]
    assert monday.day == date(2026, 12, 7) and monday.items == [overnight]
    assert week.hours == [0, 1] and (monday.timed[0].row, monday.timed[0].rows) == (1, 4)


def meeting_at(title: str, start: datetime, minutes: int) -> CalendarItem:
    return item(title, start, start + timedelta(minutes=minutes), kind="meeting", all_day=False)


def test_a_half_hour_block_is_short_and_a_longer_one_is_not() -> None:
    at = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
    week = build_week(
        [
            meeting_at("Stand-up", at, 30),
            meeting_at("Check-in", at + timedelta(hours=1), 15),
            meeting_at("Workshop", at + timedelta(hours=2), 60),
        ],
        UTC,
        date(2026, 12, 3),
        MONDAY,
    )
    thursday = next(c for c in week.row.days if c.day == date(2026, 12, 3))
    assert [(b.item.title, b.rows, b.short) for b in thursday.timed] == [
        ("Stand-up", 1, True),
        ("Check-in", 1, True),
        ("Workshop", 2, False),
    ]


def test_a_day_shows_three_overlapping_lanes_and_counts_the_rest() -> None:
    at = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
    # Five meetings at 10:00 (the fourth and fifth past the lanes), and a later run of four at 14:00.
    morning = [meeting_at(f"Morning {n}", at, 60) for n in range(5)]
    afternoon = [meeting_at(f"Afternoon {n}", at + timedelta(hours=4), 30) for n in range(4)]
    alone = meeting_at("Alone", at + timedelta(hours=6), 30)
    week = build_week([*morning, *afternoon, alone], UTC, date(2026, 12, 3), MONDAY)
    thursday = next(c for c in week.row.days if c.day == date(2026, 12, 3))
    assert TIMED_LANES == 3
    assert len(thursday.timed) == 7 and max(b.lane for b in thursday.timed) == 2
    by_title = {b.item.title: b for b in thursday.timed}
    # The two busy runs share their width by three and leave room for "+N"; the lone meeting has the whole column.
    assert {(b.lanes, b.more) for t, b in by_title.items() if t != "Alone"} == {(3, True)}
    assert (by_title["Alone"].lanes, by_title["Alone"].more) == (1, False)
    # Rows from 10:00: the morning run is rows 1-2, the afternoon one row 9.
    assert thursday.timed_more == [TimedMore(row=1, rows=2, count=2), TimedMore(row=9, rows=1, count=1)]
    # The day's list still holds every item: "+N" opens it.
    assert len(thursday.items) == 10


def test_a_day_with_three_lanes_or_fewer_has_no_plus_n() -> None:
    at = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
    week = build_week([meeting_at(f"Call {n}", at, 30) for n in range(3)], UTC, date(2026, 12, 3), MONDAY)
    thursday = next(c for c in week.row.days if c.day == date(2026, 12, 3))
    assert len(thursday.timed) == 3 and thursday.timed_more == []


@pytest.mark.parametrize(
    ("locale", "expected"),
    [
        ("en", ["12 AM", "9 AM", "12 PM", "2 PM"]),
        ("th", ["00", "09", "12", "14"]),
        ("fr", ["00", "09", "12", "14"]),
        ("zh", ["0时", "9时", "12时", "14时"]),
        ("not-a-locale", ["12 AM", "9 AM", "12 PM", "2 PM"]),
    ],
)
def test_hour_labels_follow_the_languages_clock(locale: str, expected: list[str]) -> None:
    assert hour_labels([0, 9, 12, 14], locale) == expected


def test_month_shows_a_timed_item_begun_before_the_grid_on_its_first_day() -> None:
    # December 2026 from Monday: the grid starts on 30 Nov. A meeting from 29 Nov 22:00 to 30 Nov 01:00 runs into it.
    overnight = meeting_at("Overnight release", datetime(2026, 11, 29, 22, 0, tzinfo=UTC), 180)
    rows = build_month([overnight], UTC, date(2026, 12, 1), MONDAY)
    assert rows[0].days[0].day == date(2026, 11, 30) and rows[0].days[0].items == [overnight]
    # One that ended before the grid's first day is not shown.
    ended = meeting_at("Earlier call", datetime(2026, 11, 29, 20, 0, tzinfo=UTC), 60)
    assert all(not c.items for row in build_month([ended], UTC, date(2026, 12, 1), MONDAY) for c in row.days)
    # In Bangkok the same meeting starts on 30 Nov (05:00) and stays on that day.
    rows = build_month([overnight], BANGKOK, date(2026, 12, 1), MONDAY)
    assert rows[0].days[0].items == [overnight]


def test_hidden_runs_that_share_a_row_get_one_plus_n() -> None:
    # Three lanes busy 10:00-11:00; then 10:00-10:15 and 10:15-10:45 past them: they touch in minutes
    # but both sit on the 10:00 row, so one "+2" covers them (two "+1" would cover each other).
    at = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
    busy = [meeting_at(f"Busy {n}", at, 60) for n in range(3)]
    early = meeting_at("Early", at, 15)
    later = meeting_at("Later", at + timedelta(minutes=15), 30)
    week = build_week([*busy, early, later], UTC, date(2026, 12, 3), MONDAY)
    thursday = next(c for c in week.row.days if c.day == date(2026, 12, 3))
    assert thursday.timed_more == [TimedMore(row=1, rows=2, count=2)]


def test_a_block_covers_every_row_it_touches() -> None:
    # 10:15-10:45 touches the 10:00 and the 10:30 rows: two rows, not a short block drawn at 10:00-10:30.
    at = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
    week = build_week(
        [meeting_at("Anchor", at, 30), meeting_at("Quarter past", at + timedelta(minutes=15), 30)],
        UTC,
        date(2026, 12, 3),
        MONDAY,
    )
    thursday = next(c for c in week.row.days if c.day == date(2026, 12, 3))
    quarter = next(b for b in thursday.timed if b.item.title == "Quarter past")
    assert (quarter.row, quarter.rows, quarter.short) == (1, 2, False)


def test_back_to_back_quarter_hours_on_one_row_do_not_cover_each_other() -> None:
    # 10:00-10:15 and 10:15-10:30 are both drawn on the 10:00 row: side by side, not one on the other.
    at = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)
    week = build_week(
        [meeting_at("First quarter", at, 15), meeting_at("Second quarter", at + timedelta(minutes=15), 15)],
        UTC,
        date(2026, 12, 3),
        MONDAY,
    )
    thursday = next(c for c in week.row.days if c.day == date(2026, 12, 3))
    assert [(b.row, b.rows, b.lane, b.lanes) for b in thursday.timed] == [(1, 1, 0, 2), (1, 1, 1, 2)]
