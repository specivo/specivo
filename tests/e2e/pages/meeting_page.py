"""Page Object Model for the meeting pages (/projects/KEY/meetings/...).

The list (``meeting-row`` per meeting), the form (``meeting-form``), and the
meeting page: its tabs (``meeting-tab-<name>``), the player
(``[data-sp-transcript-player]``), the transcript (``transcript-passage``
items with ``id="p<number>"``, their times ``transcript-time``) and the Links
tab's attach form.
"""

from __future__ import annotations

from playwright.sync_api import Locator, Page, expect


class MeetingList:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.new = page.get_by_test_id("meeting-new")
        self.rows = page.get_by_test_id("meeting-row")

    def open(self, key: str) -> None:
        self.page.goto(f"/projects/{key}/meetings/")
        expect(self.page.locator("h1")).to_contain_text("Meetings")

    def row(self, title: str) -> Locator:
        return self.rows.filter(has_text=title)


class MeetingForm:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.form = page.get_by_test_id("meeting-form")
        self.title = page.locator("#sp-mf-title")
        self.date = page.locator("#sp-mf-date")
        self.start = page.locator("#sp-mf-start")
        self.end = page.locator("#sp-mf-end")
        self.timezone = page.locator("#sp-mf-timezone")
        self.location = page.locator("#sp-mf-location")
        self.people = page.get_by_test_id("meeting-people")
        self.new_guest = page.get_by_test_id("meeting-new-guest")
        self.new_guest_add = page.get_by_test_id("meeting-new-guest-add")
        self.save = page.get_by_test_id("meeting-save")

    def wait_ready(self) -> None:
        expect(self.form).to_be_visible()
        self.page.wait_for_function("() => window.Alpine !== undefined")

    def add_guest(self, name: str) -> None:
        self.new_guest.fill(name)
        self.new_guest_add.click()
        expect(self.people).to_contain_text(name)


class MeetingPage:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.header = page.get_by_test_id("meeting-header")
        self.details = page.get_by_test_id("meeting-details")
        self.player = page.locator("[data-sp-transcript-player]")
        self.passages = page.get_by_test_id("transcript-passage")
        self.status = page.get_by_test_id("transcript-status")
        self.link_target = page.get_by_test_id("meeting-link-target")
        self.link_submit = page.get_by_test_id("meeting-link-submit")
        self.links = page.get_by_test_id("meeting-link")

    def open(self, key: str, number: int, suffix: str = "") -> None:
        self.page.goto(f"/projects/{key}/meetings/{number}/{suffix}")
        expect(self.header).to_be_visible()

    def tab(self, name: str) -> Locator:
        return self.page.get_by_test_id(f"meeting-tab-{name}")

    def passage(self, number: int) -> Locator:
        return self.page.locator(f"#p{number}")

    def time_of(self, number: int) -> Locator:
        return self.passage(number).get_by_test_id("transcript-time")

    def current_time(self) -> float:
        return float(self.player.evaluate("el => el.currentTime"))
