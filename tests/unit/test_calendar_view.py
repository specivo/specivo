"""The calendar pages' URL state (:mod:`specivo.web.calendar_view`): parsing, defaults and pager links."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from specivo.services import calendar_service
from specivo.web.calendar_view import (
    MAX_DAYS,
    STEP_DAYS,
    CalendarState,
    Period,
    pager_links,
    parse_state,
    period_of,
)

pytestmark = pytest.mark.unit


def test_period_is_two_weeks_by_default() -> None:
    state = parse_state(start="2026-12-01", days="14", kinds=["version"], assignee="me", project=True)
    assert state == CalendarState(start=date(2026, 12, 1), kinds=("version",), assignee="me")
    links = pager_links(state, Period(date(2026, 12, 1), 14, date(2026, 12, 3)), "/p/")
    assert links.previous == "/p/?date=2026-11-17&kinds=version&assignee=me"
    assert links.more == "/p/?date=2026-12-01&days=28&kinds=version&assignee=me"
    widest = pager_links(parse_state(days="84"), Period(date(2026, 12, 1), 84, date(2026, 12, 3)), "/p/")
    assert widest.more == "" and widest.more_from is None


def test_out_of_range_values_take_their_defaults() -> None:
    state = parse_state(view="year", start="1800-01-01", days=str(MAX_DAYS + 1), kinds=["bogus"], assignee="x")
    assert state == CalendarState()
    assert parse_state(days="abc").days == STEP_DAYS
    assert parse_state(start="2026-13-40").start is None


def test_every_default_kind_is_no_filter() -> None:
    assert (
        parse_state(kinds=["issue_due,issue_start", "version", "sprint", "recurring", "meeting", "request"]).kinds == ()
    )
    assert parse_state(kinds=["sprint,VERSION"]).kinds == ("version", "sprint")
    assert parse_state(kinds=["issue_span,version"]).kinds == ("version",)


def test_the_url_leaves_defaults_out() -> None:
    assert CalendarState().url("/calendar/") == "/calendar/"
    assert CalendarState(days=28).url("/calendar/", start=date(2026, 12, 3)) == "/calendar/?date=2026-12-03&days=28"


def test_pager_links_after_load_more() -> None:
    state = parse_state(days="28")
    links = pager_links(state, Period(date(2026, 12, 3), 28, date(2026, 12, 3)), "/calendar/")
    assert links.next == "/calendar/?date=2026-12-31&days=28"
    assert links.previous == "/calendar/?date=2026-11-05&days=28"
    assert links.today == "/calendar/?days=28"
    assert links.more == "/calendar/?days=42" and links.more_from == date(2026, 12, 31)


def test_window_spans_whole_days_across_a_clock_change() -> None:
    # Clocks go back in Paris on 25 Oct 2026: that day has 25 hours.
    window = Period(date(2026, 10, 25), 1, date(2026, 10, 25)).window("Europe/Paris")
    assert window.until - window.since == timedelta(hours=25)
    assert window.since.isoformat() == "2026-10-24T22:00:00+00:00"
    bangkok = Period(date(2026, 12, 3), 14, date(2026, 12, 3)).window("Asia/Bangkok")
    assert bangkok.since.isoformat() == "2026-12-02T17:00:00+00:00"
    assert bangkok.until - bangkok.since == timedelta(days=14)


def test_month_period_is_the_weeks_of_the_month(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    monkeypatch.setattr(calendar_service, "utc_now", lambda: datetime(2026, 12, 2, 18, 0, tzinfo=UTC))
    state = parse_state(view="month", start="2026-12-17", days="28")
    assert state.view == "month" and state.days == STEP_DAYS  # days is the agenda's alone
    monday = period_of(state, "UTC", 0)
    assert (monday.first, monday.days, monday.selected) == (date(2026, 11, 30), 35, date(2026, 12, 17))
    sunday = period_of(state, "UTC", 6)
    assert (sunday.first, sunday.days) == (date(2026, 11, 29), 35)
    # No date: today's month in the reader's zone (3 Dec in Bangkok, 2 Dec in UTC).
    today = period_of(parse_state(view="month"), "Asia/Bangkok", 0)
    assert today.selected == today.today == date(2026, 12, 3)
    links = pager_links(state, monday, "/c/")
    assert links.previous == "/c/?view=month&date=2026-11-01"
    assert links.next == "/c/?view=month&date=2027-01-01"
    assert links.today == "/c/?view=month" and links.more == "" and links.previous_day == ""
    jan_state = parse_state(view="month", start="2027-01-20")
    january = pager_links(jan_state, period_of(jan_state, "UTC", 0), "/c/")
    assert january.previous == "/c/?view=month&date=2026-12-01"


def test_week_period_and_its_day_pager(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    monkeypatch.setattr(calendar_service, "utc_now", lambda: datetime(2026, 12, 2, 18, 0, tzinfo=UTC))
    state = parse_state(view="week", start="2026-12-31", kinds=["sprint"])
    period = period_of(state, "UTC", 0)
    assert (period.first, period.days, period.last) == (date(2026, 12, 28), 7, date(2027, 1, 3))
    links = pager_links(state, period, "/c/")
    assert links.previous == "/c/?view=week&date=2026-12-24&kinds=sprint"
    assert links.next == "/c/?view=week&date=2027-01-07&kinds=sprint"
    assert links.previous_day == "/c/?view=week&date=2026-12-30&kinds=sprint"
    assert links.next_day == "/c/?view=week&date=2027-01-01&kinds=sprint"


def test_switching_views_keeps_the_date_and_filters() -> None:
    state = parse_state(view="month", start="2026-12-17", kinds=["sprint"], assignee="me", project=True)
    assert state.url("/p/", view="agenda") == "/p/?date=2026-12-17&kinds=sprint&assignee=me"
    assert state.url("/p/", view="week") == "/p/?view=week&date=2026-12-17&kinds=sprint&assignee=me"


def test_kinds_none_alone_is_an_empty_selection() -> None:
    from specivo.services.calendar_service import known_kinds
    from specivo.web.calendar_view import FILTER_KINDS, NO_KINDS

    assert NO_KINDS not in known_kinds()
    empty = parse_state(kinds=[NO_KINDS])
    assert empty.kinds == (NO_KINDS,) and empty.no_kinds
    assert not any(empty.shows(kind) for kind in FILTER_KINDS)
    assert empty.url("/p/") == "/p/?kinds=none"
    # Unknown kinds and the span count as none ticked; the case is ignored.
    assert parse_state(kinds=["NONE", "bogus", "issue_span"]).no_kinds
    # Next to a real kind (the form sends the sentinel with every submit) it is ignored.
    assert parse_state(kinds=[NO_KINDS, "version"]).kinds == ("version",)
    every = parse_state(kinds=[NO_KINDS, *FILTER_KINDS])
    assert every.kinds == () and not every.no_kinds
    # No kinds parameter at all is still no filter.
    assert parse_state().kinds == () and not parse_state().no_kinds
