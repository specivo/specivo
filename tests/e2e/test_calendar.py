"""E2E: the calendar pages: the agenda, the month grid and the week.

A project with dated issues assigned to the admin (relative to the server's
today, in UTC, the admin's zone): navigate the periods with htmx, filter by
kind and by assignee, open an item and come back with Back to the same view,
and the same links with JavaScript off. The grids: switch views keeping the
date, open "+N more" (its day list is loaded when the popover opens) in the
month and the week, move through the month with the keyboard, open an item
from a bar. The admin writes English: weeks start on Sunday.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from playwright.sync_api import Browser, Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.calendar_page import CalendarGrid, CalendarPage, join_as_developer

pytestmark = [pytest.mark.e2e]


def popover_request(url: str, headers: dict[str, str], day: str) -> bool:
    """Whether a request is the day popover's: *day*'s URL, answered with the day's list alone."""
    return f"date={day}" in url and headers.get("hx-target") == "sp-cal-pop-body"


def ends(path: str) -> re.Pattern[str]:
    """A URL ending in *path* (the server's address in front)."""
    return re.compile(re.escape(path) + "$")


def _today():
    return datetime.now(UTC).date()


@pytest.fixture
def world(api_client: httpx.Client) -> dict:
    """A project with three issues of the admin's and one version, each on a known day."""
    project = create_project(api_client, "CAL")
    key = project["key"]
    admin = api_client.get("/api/v1/users/autocomplete/", params={"q": "e2e_admin"}).json()[0]
    join_as_developer(api_client, key, admin["id"])
    today = _today()
    version = api_client.post(
        f"/api/v1/projects/{key}/versions/",
        json={"name": "2.0", "effective_date": (today + timedelta(days=3)).isoformat()},
    )
    assert version.status_code == 201, version.text
    due = {
        "Draft the release notes": today + timedelta(days=2),
        "Book the venue": today + timedelta(days=16),
        "Check the invoices": today + timedelta(days=6),
    }
    made = {}
    for subject, on in due.items():
        fields = {"due_date": on.isoformat(), "assigned_to_id": admin["id"]}
        if subject == "Check the invoices":
            fields["fixed_version_id"] = version.json()["id"]  # due after the version: at risk
        made[subject] = create_issue(api_client, key, subject, **fields)
    unassigned = create_issue(api_client, key, "Water the plants", due_date=(today + timedelta(days=1)).isoformat())
    return {"key": key, "issues": made, "unassigned": unassigned, "admin": admin["login"], "today": today}


def test_navigate_periods_and_back(admin_page: Page, world: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    cal = CalendarPage(admin_page)
    cal.open_project(world["key"])
    today = world["today"]
    cal.range_starts(today.isoformat())
    expect(cal.item("Draft the release notes")).to_be_visible()
    expect(cal.item("Book the venue")).to_have_count(0)
    at_risk = cal.item("Check the invoices").locator(".sp-cal-marker-risk")
    expect(at_risk).to_contain_text("Due after version 2.0")

    cal.next.click()
    cal.wait_swapped()
    next_start = (today + timedelta(days=14)).isoformat()
    expect(admin_page).to_have_url(ends(f"/projects/{world['key']}/calendar/?date={next_start}"))
    cal.range_starts(next_start)
    expect(cal.item("Book the venue")).to_be_visible()
    # The live region outside the swapped body says what the new period holds.
    expect(admin_page.get_by_test_id("cal-status")).to_contain_text("1 day with items")

    cal.previous.click()
    cal.wait_swapped()
    cal.range_starts(today.isoformat())
    cal.next.click()
    cal.wait_swapped()
    cal.today.click()
    cal.wait_swapped()
    cal.range_starts(today.isoformat())
    expect(admin_page).to_have_url(ends(f"/projects/{world['key']}/calendar/"))

    admin_page.go_back()
    cal.range_starts(next_start)
    expect(cal.item("Book the venue")).to_be_visible()
    tracker.assert_no_errors()


def test_load_more_moves_focus_to_the_first_added_day(admin_page: Page, world: dict) -> None:
    cal = CalendarPage(admin_page)
    cal.open_project(world["key"])
    cal.more.click()
    expect(cal.item("Book the venue")).to_be_visible()
    added = (world["today"] + timedelta(days=16)).isoformat()
    # Day 15 is empty: the focus goes to the first added day that has items.
    expect(admin_page.locator(f"#sp-cal-day-{(world['today'] + timedelta(days=16)).isoformat()}")).to_be_focused()
    expect(cal.day(added)).to_be_visible()
    expect(admin_page).to_have_url(ends(f"/projects/{world['key']}/calendar/?days=28"))


def test_filter_by_kind_and_reload(admin_page: Page, world: dict) -> None:
    cal = CalendarPage(admin_page)
    cal.open_project(world["key"])
    for label in ("Meetings", "Due dates", "Start dates", "Sprints", "Recurring tasks"):
        cal.kind_box(label).uncheck()
    cal.apply.click()
    cal.wait_swapped()
    expect(admin_page).to_have_url(ends(f"/projects/{world['key']}/calendar/?kinds=version"))
    expect(admin_page.get_by_test_id("cal-item")).to_have_count(1)
    expect(cal.item("2.0")).to_be_visible()
    admin_page.reload()
    expect(admin_page.get_by_test_id("cal-item")).to_have_count(1)
    expect(cal.kind_box("Versions")).to_be_checked()
    expect(cal.kind_box("Due dates")).not_to_be_checked()
    admin_page.get_by_test_id("cal-clear").click()
    cal.wait_swapped()
    expect(cal.item("Draft the release notes")).to_be_visible()


def test_filter_by_assignee(admin_page: Page, world: dict) -> None:
    cal = CalendarPage(admin_page)
    cal.open_project(world["key"])
    expect(cal.item("Water the plants")).to_be_visible()
    field = admin_page.locator("#sp-cal-assignee")
    field.fill("e2e_adm")
    admin_page.get_by_role("option").filter(has_text="e2e_admin").first.click()
    cal.wait_swapped()
    expect(admin_page).to_have_url(ends(f"/projects/{world['key']}/calendar/?assignee={world['admin']}"))
    expect(cal.item("Water the plants")).to_have_count(0)
    expect(cal.item("Draft the release notes")).to_be_visible()


KIND_LABELS = ("Meetings", "Due dates", "Start dates", "Versions", "Sprints", "Recurring tasks")


def test_untick_every_kind_shows_nothing_and_says_why(admin_page: Page, world: dict) -> None:
    cal = CalendarPage(admin_page)
    cal.open_project(world["key"])
    for label in KIND_LABELS:
        cal.kind_box(label).uncheck()
    cal.apply.click()
    cal.wait_swapped()
    expect(admin_page).to_have_url(ends(f"/projects/{world['key']}/calendar/?kinds=none"))
    expect(admin_page.get_by_test_id("cal-item")).to_have_count(0)
    expect(cal.empty).to_contain_text("Tick at least one kind")
    admin_page.reload()
    expect(cal.empty).to_contain_text("Tick at least one kind")
    for label in KIND_LABELS:
        expect(cal.kind_box(label)).not_to_be_checked()
    cal.kind_box("Due dates").check()
    cal.apply.click()
    cal.wait_swapped()
    expect(admin_page).to_have_url(ends(f"/projects/{world['key']}/calendar/?kinds=issue_due"))
    expect(cal.item("Draft the release notes")).to_be_visible()


def test_back_after_a_filter_change_keeps_the_assignee_chip(admin_page: Page, world: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    cal = CalendarPage(admin_page)
    key, admin = world["key"], world["admin"]
    cal.open_project(key, f"?assignee={admin}")
    chip = admin_page.get_by_test_id("cal-assignee").locator('[data-filter-chip="assignee"]')
    expect(chip).to_be_visible()
    for label in KIND_LABELS:
        if label != "Due dates":
            cal.kind_box(label).uncheck()
    cal.apply.click()
    cal.wait_swapped()
    expect(admin_page).to_have_url(ends(f"/projects/{key}/calendar/?kinds=issue_due&assignee={admin}"))
    expect(chip).to_be_visible()
    versions = admin_page.locator('[data-testid="cal-item"][data-kind="version"]')
    expect(versions).to_have_count(0)

    admin_page.go_back()
    expect(admin_page).to_have_url(ends(f"/projects/{key}/calendar/?assignee={admin}"))
    expect(chip).to_be_visible()
    expect(cal.kind_box("Versions")).to_be_checked()
    expect(versions).to_have_count(1)  # versions stay under an assignee filter: they are the project's dates
    expect(cal.item("Draft the release notes")).to_be_visible()
    expect(cal.item("Water the plants")).to_have_count(0)
    # The restored chip still works: clearing it lists everyone's items again.
    chip.locator(".sp-filter-chip-clear").click()
    cal.wait_swapped()
    expect(admin_page).to_have_url(ends(f"/projects/{key}/calendar/"))
    expect(cal.item("Water the plants")).to_be_visible()
    tracker.assert_no_errors()


def test_open_an_item_and_back_keeps_the_state(admin_page: Page, world: dict) -> None:
    cal = CalendarPage(admin_page)
    cal.open_project(world["key"], "?kinds=issue_due")
    cal.next.click()
    cal.wait_swapped()
    cal.item_link("Book the venue").click()
    expect(admin_page.locator("h1")).to_contain_text("Book the venue")
    admin_page.go_back()
    cal.range_starts((world["today"] + timedelta(days=14)).isoformat())
    expect(cal.item("Book the venue")).to_be_visible()
    expect(cal.kind_box("Versions")).not_to_be_checked()


def test_links_work_without_javascript(browser: Browser, e2e_server: str, _admin_auth, world: dict) -> None:
    _, cookies = _admin_auth
    context = browser.new_context(base_url=e2e_server, java_script_enabled=False)
    context.add_cookies(cookies)
    page = context.new_page()
    try:
        cal = CalendarPage(page)
        cal.open_project(world["key"])
        cal.next.click()
        next_start = (world["today"] + timedelta(days=14)).isoformat()
        expect(page).to_have_url(ends(f"/projects/{world['key']}/calendar/?date={next_start}"))
        expect(cal.item("Book the venue")).to_be_visible()
        cal.kind_box("Due dates").uncheck()
        cal.apply.click()
        expect(cal.item("Book the venue")).to_have_count(0)
        cal.today.click()
        cal.range_starts(world["today"].isoformat())
    finally:
        context.close()


def test_my_calendar_from_the_sidebar(admin_page: Page, world: dict) -> None:
    admin_page.goto("/")
    admin_page.get_by_test_id("sidebar-calendar").click()
    cal = CalendarPage(admin_page)
    expect(cal.body).to_be_visible()
    expect(admin_page.locator("h1")).to_have_text("My calendar")
    # Earlier tests left their own projects behind: pick this one's issue by its key.
    key = world["issues"]["Draft the release notes"]["key"]
    row = admin_page.locator(f'[data-testid="cal-item"][data-ref="{key}"]')
    expect(row).to_contain_text("Draft the release notes")
    expect(row.locator(".sp-cal-project")).to_have_text(f"Project: {world['key']}")


# ---------------------------------------------------------------------------
# Month and week
# ---------------------------------------------------------------------------


@pytest.fixture
def busy(api_client: httpx.Client, world: dict) -> dict:
    """Five issues due on one day of the admin's, nine days from today (so "+2 more" shows)."""
    day = world["today"] + timedelta(days=9)
    admin = api_client.get("/api/v1/users/autocomplete/", params={"q": "e2e_admin"}).json()[0]
    titles = [f"Busy errand {n}" for n in range(5)]
    for title in titles:
        create_issue(api_client, world["key"], title, due_date=day.isoformat(), assigned_to_id=admin["id"])
    return {**world, "busy_day": day, "busy_titles": titles}


def test_switch_views_keeps_the_date_and_the_filters(admin_page: Page, world: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    cal, grid = CalendarPage(admin_page), CalendarGrid(admin_page)
    key, day = world["key"], (world["today"] + timedelta(days=2)).isoformat()
    cal.open_project(key, f"?date={day}&kinds=issue_due")
    grid.view_link("month").click()
    cal.wait_swapped()
    expect(admin_page).to_have_url(ends(f"/projects/{key}/calendar/?view=month&date={day}&kinds=issue_due"))
    expect(grid.bar(day, "Draft the release notes")).to_be_visible()
    expect(grid.cell(day)).to_have_attribute("tabindex", "0")
    grid.view_link("week").click()
    cal.wait_swapped()
    expect(admin_page).to_have_url(ends(f"/projects/{key}/calendar/?view=week&date={day}&kinds=issue_due"))
    expect(grid.week).to_be_visible()
    expect(grid.bar(day, "Draft the release notes")).to_be_visible()
    grid.view_link("agenda").click()
    cal.wait_swapped()
    expect(admin_page).to_have_url(ends(f"/projects/{key}/calendar/?date={day}&kinds=issue_due"))
    cal.range_starts(day)
    admin_page.go_back()
    expect(grid.week).to_be_visible()
    tracker.assert_no_errors()


def test_more_opens_the_days_list_in_a_popover(admin_page: Page, busy: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    cal, grid = CalendarPage(admin_page), CalendarGrid(admin_page)
    day = busy["busy_day"].isoformat()
    cal.open_project(busy["key"], f"?view=month&date={day}")
    expect(grid.cell(day).get_by_test_id("cal-bar")).to_have_count(3)
    expect(grid.more(day)).to_have_text(re.compile(r"^\+2 more"))
    # The page holds no copy of the day's list: the popover asks for it when it opens.
    expect(admin_page.get_by_test_id("cal-month").locator("template")).to_have_count(0)
    with admin_page.expect_request(lambda r: popover_request(r.url, r.headers, day)):
        grid.more(day).click()
    expect(grid.popover).to_be_visible()
    for title in busy["busy_titles"]:
        expect(grid.popover.get_by_test_id("cal-item").filter(has_text=title)).to_be_visible()
    expect(admin_page.locator("#sp-cal-pop-h")).to_be_focused()
    # The URL did not change: the popover is not a navigation.
    expect(admin_page).to_have_url(ends(f"/projects/{busy['key']}/calendar/?view=month&date={day}"))
    admin_page.keyboard.press("Escape")
    expect(grid.popover).to_be_hidden()
    expect(grid.cell(day)).to_be_focused()
    grid.more(day).click()
    grid.popover.get_by_test_id("cal-popover-close").click()
    expect(grid.popover).to_be_hidden()
    expect(grid.more(day)).to_have_attribute("aria-expanded", "false")
    # A press outside the grid (the page heading) closes it too.
    grid.more(day).click()
    expect(grid.popover).to_be_visible()
    admin_page.locator("h1").first.click()
    expect(grid.popover).to_be_hidden()
    tracker.assert_no_errors()


def test_keyboard_moves_through_the_month_and_enter_lists_the_day(admin_page: Page, busy: dict) -> None:
    cal, grid = CalendarPage(admin_page), CalendarGrid(admin_page)
    busy_day = busy["busy_day"]
    iso = busy_day.isoformat()
    cal.open_project(busy["key"], f"?view=month&date={iso}")
    cell = grid.cell(iso)
    # One tab stop: the selected day; the links inside the cells are out of the tab order.
    expect(cell).to_have_attribute("tabindex", "0")
    expect(cell.locator("a").first).to_have_attribute("tabindex", "-1")
    column = cell.evaluate("el => Array.from(el.parentElement.children).indexOf(el)")
    has_next_row = cell.evaluate("el => !!el.parentElement.nextElementSibling")
    cell.focus()
    admin_page.keyboard.press("Home")
    expect(grid.cell((busy_day - timedelta(days=column)).isoformat())).to_be_focused()
    for _ in range(column):
        admin_page.keyboard.press("ArrowRight")
    expect(cell).to_be_focused()
    there, back = ("ArrowDown", "ArrowUp") if has_next_row else ("ArrowUp", "ArrowDown")
    admin_page.keyboard.press(there)
    week = timedelta(days=7 if has_next_row else -7)
    expect(grid.cell((busy_day + week).isoformat())).to_be_focused()
    expect(grid.cell((busy_day + week).isoformat())).to_have_attribute("tabindex", "0")
    admin_page.keyboard.press(back)
    expect(cell).to_be_focused()
    expect(cell).to_have_accessible_name(re.compile(r", 5 items$"))
    admin_page.keyboard.press("Enter")
    expect(grid.popover).to_be_visible()
    expect(cell.get_by_test_id("cal-more-link")).to_have_attribute("aria-expanded", "true")
    expect(grid.popover.get_by_test_id("cal-item")).to_have_count(5)
    # Tab goes into the list; Enter on an item opens it.
    admin_page.keyboard.press("Tab")
    admin_page.keyboard.press("Tab")
    focused = admin_page.evaluate("document.activeElement.className")
    assert "sp-cal-item-link" in focused, focused
    admin_page.keyboard.press("Enter")
    expect(admin_page.locator("h1")).to_contain_text("Busy errand")


def test_open_an_item_from_a_bar(admin_page: Page, world: dict) -> None:
    cal, grid = CalendarPage(admin_page), CalendarGrid(admin_page)
    day = (world["today"] + timedelta(days=2)).isoformat()
    cal.open_project(world["key"], f"?view=month&date={day}")
    grid.bar(day, "Draft the release notes").locator("a").first.click()
    expect(admin_page.locator("h1")).to_contain_text("Draft the release notes")
    admin_page.go_back()
    expect(grid.grid).to_be_visible()


def test_month_without_javascript_selects_a_day(browser: Browser, e2e_server: str, _admin_auth, world: dict) -> None:
    _, cookies = _admin_auth
    context = browser.new_context(base_url=e2e_server, java_script_enabled=False)
    context.add_cookies(cookies)
    page = context.new_page()
    try:
        cal, grid = CalendarPage(page), CalendarGrid(page)
        day = world["today"] + timedelta(days=2)
        cal.open_project(world["key"], f"?view=month&date={world['today'].isoformat()}")
        grid.cell(day.isoformat()).locator(".sp-cal-cell-num").click()
        expect(page).to_have_url(ends(f"/projects/{world['key']}/calendar/?view=month&date={day.isoformat()}"))
        expect(grid.daylist).to_have_attribute("data-date", day.isoformat())
        expect(grid.daylist.get_by_test_id("cal-item").filter(has_text="Draft the release notes")).to_be_visible()
    finally:
        context.close()


@pytest.fixture
def crowded(api_client: httpx.Client, world: dict) -> dict:
    """Fourteen issues due on one day of the admin's, ten days from today: more than a week column's twelve lanes."""
    day = world["today"] + timedelta(days=10)
    admin = api_client.get("/api/v1/users/autocomplete/", params={"q": "e2e_admin"}).json()[0]
    titles = [f"Crowded errand {n:02d}" for n in range(14)]
    for title in titles:
        create_issue(api_client, world["key"], title, due_date=day.isoformat(), assigned_to_id=admin["id"])
    return {**world, "crowded_day": day, "crowded_titles": titles}


def test_week_more_opens_the_days_list_in_a_popover(admin_page: Page, crowded: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    cal, grid = CalendarPage(admin_page), CalendarGrid(admin_page)
    day = crowded["crowded_day"].isoformat()
    query = f"?view=week&date={day}&kinds=issue_due"
    cal.open_project(crowded["key"], query)
    expect(grid.cell(day).get_by_test_id("cal-bar")).to_have_count(12)
    more = grid.more(day)
    expect(more).to_have_text(re.compile(r"^\+2 more"))
    more.focus()
    admin_page.keyboard.press("Enter")
    expect(grid.popover).to_be_visible()
    expect(admin_page.locator("#sp-cal-pop-h")).to_be_focused()
    expect(more).to_have_attribute("aria-expanded", "true")
    expect(grid.popover.get_by_test_id("cal-item")).to_have_count(14)
    for title in crowded["crowded_titles"]:
        expect(grid.popover.get_by_test_id("cal-item").filter(has_text=title)).to_be_visible()
    expect(admin_page).to_have_url(ends(f"/projects/{crowded['key']}/calendar/{query}"))
    # A screen reader hears the day's count once the list is in, not the whole list.
    expect(admin_page.get_by_test_id("cal-status")).to_have_text("14 items")
    # Escape closes it and gives the focus back to "+N more".
    admin_page.keyboard.press("Escape")
    expect(grid.popover).to_be_hidden()
    expect(more).to_be_focused()
    expect(more).to_have_attribute("aria-expanded", "false")
    # Shift+Tab from the title leaves the popover back to its opener, not past the other days.
    admin_page.keyboard.press("Enter")
    expect(admin_page.locator("#sp-cal-pop-h")).to_be_focused()
    admin_page.keyboard.press("Shift+Tab")
    expect(grid.popover).to_be_hidden()
    expect(more).to_be_focused()
    tracker.assert_no_errors()


def test_a_day_list_that_fails_to_load_says_so(admin_page: Page, crowded: dict) -> None:
    cal, grid = CalendarPage(admin_page), CalendarGrid(admin_page)
    day = crowded["crowded_day"].isoformat()
    cal.open_project(crowded["key"], f"?view=week&date={day}&kinds=issue_due")
    admin_page.route(re.compile(r".*/calendar/\?.*"), lambda route: route.fulfill(status=500, body="down"))
    grid.more(day).click()
    expect(grid.popover).to_contain_text("This list could not be loaded. Try again.")
    expect(grid.popover.get_by_role("link", name="Open the day")).to_be_visible()
    expect(admin_page.get_by_test_id("cal-status")).to_have_text("This list could not be loaded. Try again.")
    expect(grid.popover.get_by_test_id("cal-item")).to_have_count(0)


def test_week_more_without_javascript_shows_the_days_list(
    browser: Browser, e2e_server: str, _admin_auth, crowded: dict
) -> None:
    _, cookies = _admin_auth
    context = browser.new_context(base_url=e2e_server, java_script_enabled=False)
    context.add_cookies(cookies)
    page = context.new_page()
    try:
        cal, grid = CalendarPage(page), CalendarGrid(page)
        day = crowded["crowded_day"].isoformat()
        cal.open_project(crowded["key"], f"?view=week&date={day}&kinds=issue_due")
        expect(grid.daylist).to_be_hidden()
        grid.more(day).click()
        expect(page).to_have_url(
            ends(f"/projects/{crowded['key']}/calendar/?view=week&date={day}&kinds=issue_due#sp-cal-dayl")
        )
        expect(grid.daylist).to_be_visible()
        expect(grid.daylist.get_by_test_id("cal-item")).to_have_count(14)
    finally:
        context.close()


@pytest.fixture
def meetings(api_client: httpx.Client, world: dict) -> dict:
    """Twelve days from today (UTC): five meetings from 10:00 to 11:00, and a half-hour stand-up at 13:00."""
    day = world["today"] + timedelta(days=12)
    base = f"/api/v1/projects/{world['key']}/meetings/"
    titles = [f"Parallel workshop {n}" for n in range(5)]
    for title, start, end in [*((t, "10:00", "11:00") for t in titles), ("Short stand-up", "13:00", "13:30")]:
        body = {"title": title, "starts_at": f"{day}T{start}:00", "ends_at": f"{day}T{end}:00", "timezone": "UTC"}
        resp = api_client.post(base, json=body)
        assert resp.status_code == 201, resp.text
    return {**world, "meeting_day": day, "meeting_titles": titles}


def test_week_hour_grid_caps_lanes_and_plus_n_opens_the_day(admin_page: Page, meetings: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.set_viewport_size({"width": 1280, "height": 900})
    cal, grid = CalendarPage(admin_page), CalendarGrid(admin_page)
    day = meetings["meeting_day"].isoformat()
    query = f"?view=week&date={day}&kinds=meeting"
    cal.open_project(meetings["key"], query)
    column = admin_page.locator(f'.sp-cal-hours-day[data-date="{day}"]')
    blocks = column.get_by_test_id("cal-block")
    expect(blocks).to_have_count(4)  # three of the five parallel workshops, and the stand-up
    # Every block is a 24px target at least, and the 30-minute one keeps its title on one line.
    for index in range(4):
        box = blocks.nth(index).bounding_box()
        assert box and box["height"] >= 24 and box["width"] >= 24, box
    short = blocks.filter(has_text="Short stand-up")
    expect(short).to_have_class(re.compile(r"\bsp-cal-block-short\b"))
    title = short.locator(".sp-cal-block-title").bounding_box()
    time = short.locator(".sp-cal-block-time").bounding_box()
    assert title and time and abs(title["y"] - time["y"]) < 4, (title, time)
    # "+2" opens the day's list in the popover, next to it, and Escape gives the focus back.
    more = column.get_by_test_id("cal-hours-more").get_by_role("link")
    # Visible "+2"; its name goes on for screen readers ("+2 more items at this time: <day>").
    expect(more).to_have_text(re.compile(r"^\+2 more items at this time: "))
    assert more.evaluate("link => link.firstChild.textContent") == "+2"
    with admin_page.expect_request(lambda r: popover_request(r.url, r.headers, day)):
        more.click()
    expect(grid.popover).to_be_visible()
    expect(more).to_have_attribute("aria-expanded", "true")
    expect(grid.popover.get_by_test_id("cal-item")).to_have_count(6)
    for name in meetings["meeting_titles"]:
        expect(grid.popover.get_by_test_id("cal-item").filter(has_text=name)).to_be_visible()
    pop_box, more_box = grid.popover.bounding_box(), more.bounding_box()
    assert pop_box and more_box and abs(pop_box["y"] - more_box["y"]) < 40, (pop_box, more_box)
    admin_page.keyboard.press("Escape")
    expect(grid.popover).to_be_hidden()
    expect(more).to_be_focused()
    expect(more).to_have_attribute("aria-expanded", "false")
    tracker.assert_no_errors()
