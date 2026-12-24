"""E2E: Back on pages htmx navigates, with the htmx history cache off (``base.html``).

``historyCacheSize`` is 0, so htmx keeps no snapshot of a page, and no private
title, in localStorage, where it would outlive a logout. Every Back to a URL
htmx pushed is then a history miss, and ``refreshOnHistoryMiss`` reloads that
URL from the server. These tests walk the pages that push URLs (the calendar,
the timeline's grouping links) and the issue list, go Back, and check the page
that comes back is the right one, alive, and that nothing was written to
localStorage. The timeline's zoom is the chart's own (``replaceState``) and a bar
opens its issue with a full navigation: Back there is the browser's, not htmx's.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.calendar_page import CalendarGrid, CalendarPage
from tests.e2e.pages.timeline_page import TimelinePage

pytestmark = [pytest.mark.e2e]

#: The localStorage key htmx 2 keeps its history snapshots under.
CACHE_KEY = "htmx-history-cache"


def _day(offset: int) -> str:
    return (datetime.now(UTC).date() + timedelta(days=offset)).isoformat()


def _no_snapshots(page: Page) -> None:
    assert page.evaluate("(key) => window.localStorage.getItem(key)", CACHE_KEY) is None


@pytest.fixture
def world(api_client: httpx.Client) -> dict:
    key = create_project(api_client, "HBK")["key"]
    first = create_issue(api_client, key, "Check the gutters", start_date=_day(0), due_date=_day(2))["key"]
    create_issue(api_client, key, "Paint the fence", due_date=_day(3))
    return {"key": key, "first": first}


def test_the_htmx_config_turns_the_history_cache_off(admin_page: Page, world: dict) -> None:
    admin_page.goto(f"/projects/{world['key']}/calendar/")
    config = admin_page.evaluate("() => ({size: htmx.config.historyCacheSize, miss: htmx.config.refreshOnHistoryMiss})")
    assert config == {"size": 0, "miss": True}


def test_issue_list_to_an_issue_and_back(admin_page: Page, world: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{world['key']}/issues/")
    link = admin_page.locator(".issue-table td a", has_text="Check the gutters")
    expect(link).to_be_visible()
    link.click()
    expect(admin_page.locator("h1")).to_contain_text("Check the gutters")

    admin_page.go_back()
    expect(admin_page).to_have_url(re.compile(rf"/projects/{world['key']}/issues/$"))
    expect(admin_page.locator(".issue-table td a", has_text="Paint the fence")).to_be_visible()
    _no_snapshots(admin_page)
    tracker.assert_no_errors()


def test_calendar_to_the_week_and_back(admin_page: Page, world: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    cal, grid = CalendarPage(admin_page), CalendarGrid(admin_page)
    key = world["key"]
    cal.open_project(key)
    expect(cal.item("Paint the fence")).to_be_visible()
    admin_page.evaluate("window.__hbSamePage = true")

    grid.view_link("week").click()
    cal.wait_swapped()
    expect(admin_page).to_have_url(re.compile(r"[?&]view=week"))
    expect(grid.week).to_be_visible()
    # The week came in by htmx (no reload), and htmx wrote no snapshot of the agenda it left.
    assert admin_page.evaluate("window.__hbSamePage") is True
    _no_snapshots(admin_page)

    admin_page.go_back()
    expect(admin_page).to_have_url(re.compile(rf"/projects/{key}/calendar/$"))
    expect(grid.week).to_have_count(0)
    expect(cal.item("Paint the fence")).to_be_visible()
    # A history miss: the agenda was loaded afresh from the server, not restored from a snapshot.
    assert admin_page.evaluate("window.__hbSamePage") is None
    # The reloaded page is alive: its own htmx navigation still works.
    grid.view_link("week").click()
    cal.wait_swapped()
    expect(grid.week).to_be_visible()
    _no_snapshots(admin_page)
    tracker.assert_no_errors()


def test_timeline_grouping_and_back_reloads_a_live_chart(admin_page: Page, world: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    tl = TimelinePage(admin_page)
    tl.open(world["key"])
    tl.wait_drawn()
    admin_page.evaluate("window.__hbSamePage = true")

    tl.group_link("None").click()
    expect(admin_page).to_have_url(re.compile(r"[?&]group=none"))
    tl.wait_drawn()
    # Boosted: no reload, and no snapshot of the page it left.
    assert admin_page.evaluate("window.__hbSamePage") is True
    _no_snapshots(admin_page)

    admin_page.go_back()
    expect(admin_page).to_have_url(re.compile(r"/timeline/$"))
    expect(tl.group_link("Version")).to_have_attribute("aria-current", "true")
    tl.wait_drawn()
    # A history miss: loaded afresh, its scripts run once, its chart alive.
    assert admin_page.evaluate("window.__hbSamePage") is None
    assert admin_page.evaluate("() => window.spTimelineBoots") == 1
    tl.mark("bar", world["first"]).hover()
    expect(tl.tooltip()).to_contain_text("Check the gutters")
    _no_snapshots(admin_page)
    tracker.assert_no_errors()


def test_a_cache_left_from_before_is_dropped_on_load(admin_page: Page, world: dict) -> None:
    calendar = f"/projects/{world['key']}/calendar/"
    admin_page.goto(f"/projects/{world['key']}/issues/")
    admin_page.evaluate(
        "([key, url]) => localStorage.setItem(key, JSON.stringify([{url, content: '<p>Old private title</p>',"
        " title: 'Old', scroll: 0}]))",
        [CACHE_KEY, calendar],
    )
    admin_page.goto(calendar)
    expect(CalendarPage(admin_page).body).to_be_visible()
    _no_snapshots(admin_page)
    expect(admin_page.get_by_text("Old private title")).to_have_count(0)


def test_timeline_zoom_then_an_issue_and_back(admin_page: Page, world: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    tl = TimelinePage(admin_page)
    key, first = world["key"], world["first"]
    tl.open(key)
    tl.wait_drawn()
    tl.zoom_link("Days").click()
    expect(admin_page).to_have_url(re.compile(r"[?&]zoom=day"))

    tl.mark("bar", first).click()
    expect(admin_page).to_have_url(re.compile(rf"/issue/{first}/$"))

    admin_page.go_back()
    expect(admin_page).to_have_url(re.compile(r"/timeline/\?zoom=day$"))
    tl.wait_drawn()
    expect(tl.zoom_link("Days")).to_have_attribute("aria-current", "true")
    expect(tl.chart).to_have_attribute("data-zoom", "day")
    tl.mark("bar", first).hover()
    expect(tl.tooltip()).to_contain_text("Check the gutters")
    assert admin_page.evaluate("() => window.spTimelineBoots") == 1
    _no_snapshots(admin_page)
    tracker.assert_no_errors()
