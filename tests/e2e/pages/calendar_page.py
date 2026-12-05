"""Page Object Model for the calendar pages (/calendar/, /projects/KEY/calendar/)."""

from __future__ import annotations

import httpx
from playwright.sync_api import Locator, Page, expect


class CalendarPage:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.body = page.get_by_test_id("calendar")
        self.range = page.get_by_test_id("cal-range")
        self.previous = page.get_by_test_id("cal-prev")
        self.next = page.get_by_test_id("cal-next")
        self.today = page.get_by_test_id("cal-today")
        self.more = page.get_by_test_id("cal-more")
        self.apply = page.get_by_test_id("cal-apply")
        self.overdue = page.get_by_test_id("cal-overdue")
        self.empty = page.get_by_test_id("cal-empty")

    def open_mine(self, query: str = "") -> None:
        self.page.goto("/calendar/" + query)
        expect(self.body).to_be_visible()

    def open_project(self, key: str, query: str = "") -> None:
        self.page.goto(f"/projects/{key}/calendar/" + query)
        expect(self.body).to_be_visible()

    def item(self, title: str) -> Locator:
        return self.page.get_by_test_id("cal-item").filter(has_text=title)

    def item_link(self, title: str) -> Locator:
        return self.item(title).locator("a.sp-cal-item-link")

    def day(self, iso: str) -> Locator:
        return self.page.locator(f'[data-testid="cal-day"][data-day="{iso}"]')

    def kind_box(self, label: str) -> Locator:
        return self.page.get_by_test_id("cal-filters").get_by_label(label, exact=True)

    def range_starts(self, iso: str) -> None:
        expect(self.range.locator("time").first).to_have_attribute("datetime", iso)

    def wait_swapped(self) -> None:
        """After an htmx navigation: the period heading has the focus again."""
        expect(self.range).to_be_focused()


def join_as_developer(api: httpx.Client, project_key: str, user_id: int) -> None:
    """Make *user_id* a Developer of *project_key* (so issues can be assigned to them); a repeat is fine."""
    roles = api.get("/api/v1/admin/roles/", params={"limit": 100}).json()["items"]
    role_id = next(role["id"] for role in roles if role["name"] == "Developer")
    resp = api.post(f"/api/v1/projects/{project_key}/members/", json={"user_id": user_id, "role_ids": [role_id]})
    assert resp.status_code in (200, 201, 409, 422), resp.text


class CalendarGrid:
    """The month grid and the week of a calendar page (?view=month, ?view=week)."""

    def __init__(self, page: Page) -> None:
        self.page = page
        self.grid = page.get_by_test_id("cal-grid")
        self.week = page.get_by_test_id("cal-week")
        self.popover = page.get_by_test_id("cal-popover")
        self.daylist = page.get_by_test_id("cal-daylist")

    def view_link(self, view: str) -> Locator:
        return self.page.get_by_test_id("cal-views").locator(f'a[data-view="{view}"]')

    def cell(self, iso: str) -> Locator:
        return self.page.locator(f'[data-testid="cal-cell"][data-date="{iso}"]')

    def bar(self, iso: str, title: str) -> Locator:
        return self.cell(iso).get_by_test_id("cal-bar").filter(has_text=title)

    def more(self, iso: str) -> Locator:
        return self.cell(iso).get_by_test_id("cal-more-link")
