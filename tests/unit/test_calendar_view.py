"""The calendar pages' URL state (:mod:`specivo.web.calendar_view`): parsing, defaults and pager links."""

from __future__ import annotations

from datetime import date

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
    assert parse_state(kinds=["issue_span"]).kinds == ("issue_span",)


def test_the_url_leaves_defaults_out() -> None:
    assert CalendarState().url("/calendar/") == "/calendar/"
    assert CalendarState(days=28).url("/calendar/", start=date(2026, 12, 3)) == "/calendar/?date=2026-12-03&days=28"
