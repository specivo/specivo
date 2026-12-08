"""Page Object Model for the meeting series pages (/projects/KEY/meeting-series/...).

The list (``series-row`` per series), the form (``series-form`` with the
shared recurrence controls), and the series page: its occurrences
(``series-occurrence`` with ``data-at``, the occurrence in UTC), each with
Prepare, Cancel this one and Agenda, and the agenda block (``agenda``).
"""

from __future__ import annotations

from playwright.sync_api import Locator, Page, expect


class SeriesList:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.new = page.get_by_test_id("series-new")
        self.rows = page.get_by_test_id("series-row")

    def open(self, key: str) -> None:
        self.page.goto(f"/projects/{key}/meeting-series/")
        expect(self.page.locator("h1")).to_contain_text("Meeting series")

    def row(self, name: str) -> Locator:
        return self.rows.filter(has_text=name)


class SeriesForm:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.form = page.get_by_test_id("series-form")
        self.name = page.locator("#sp-sf-name")
        self.date = page.locator("#sp-sf-date")
        self.start = page.locator("#sp-sf-start")
        self.duration = page.locator("#sp-sf-duration")
        self.timezone = page.locator("#sp-sf-timezone")
        self.freq = page.locator("#sp-sf-freq")
        self.interval = page.locator("#sp-sf-interval")
        self.save = page.get_by_test_id("series-save")

    def wait_ready(self) -> None:
        expect(self.form).to_be_visible()
        self.page.wait_for_function("() => window.Alpine !== undefined")

    def weekday(self, code: str) -> Locator:
        return self.page.get_by_test_id("recurrence-weekdays").locator(f'[data-day="{code}"]')

    def add_topic(self, key: str) -> None:
        field = self.page.get_by_test_id("series-add-topic")
        field.fill(key)
        option = self.page.locator("#sp-pick-sp-sf-topic-list [role=option]").filter(has_text=key).first
        expect(option).to_be_attached()
        expect(option).to_have_attribute("aria-selected", "true")
        field.press("Enter")
        expect(self.page.get_by_test_id("series-topic-list")).to_contain_text(key)


class SeriesPage:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.header = page.get_by_test_id("series-header")
        self.rule = page.get_by_test_id("series-rule")
        self.occurrences = page.get_by_test_id("series-occurrence")
        self.agenda = page.get_by_test_id("agenda")

    def open(self, key: str, series_id: int) -> None:
        self.page.goto(f"/projects/{key}/meeting-series/{series_id}/")
        expect(self.header).to_be_visible()

    def occurrence(self, n: int) -> Locator:
        return self.occurrences.nth(n)

    def prepare(self, n: int) -> None:
        self.occurrence(n).get_by_test_id("occurrence-prepare").click()

    def cancel(self, n: int) -> None:
        self.page.once("dialog", lambda dialog: dialog.accept())
        self.occurrence(n).get_by_test_id("occurrence-cancel").click()

    def show_agenda(self, n: int) -> None:
        self.occurrence(n).get_by_test_id("occurrence-agenda").click()
