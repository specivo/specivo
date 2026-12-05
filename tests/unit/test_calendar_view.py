"""The calendar pages' URL state (:mod:`specivo.web.calendar_view`): parsing, defaults and pager links."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from specivo.web.calendar_view import MAX_DAYS, STEP_DAYS, CalendarState, Period, pager_links, parse_state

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
    state = parse_state(view="month", start="1800-01-01", days=str(MAX_DAYS + 1), kinds=["bogus"], assignee="x")
    assert state == CalendarState()
    assert parse_state(days="abc").days == STEP_DAYS
    assert parse_state(start="2026-13-40").start is None


def test_every_default_kind_is_no_filter() -> None:
    assert parse_state(kinds=["issue_due,issue_start", "version", "sprint", "recurring"]).kinds == ()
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
