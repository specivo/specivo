"""E2E: Back on pages htmx navigates, with the htmx history cache off (``base.html``).

``historyCacheSize`` is 0, so htmx keeps no snapshot of a page, and no private
title, in localStorage, where it would outlive a logout. Every Back to a URL
htmx pushed is then a history miss, and ``refreshOnHistoryMiss`` reloads that
URL from the server. These tests walk the pages that push URLs (the calendar,
the timeline) and the issue list, go Back, and check the page that comes back
is the right one, alive, and that nothing was written to localStorage.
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
