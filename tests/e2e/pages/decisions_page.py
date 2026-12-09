"""Page Object Model for the decision log pages (/projects/KEY/decisions/...).

The list (``decision-row`` per decision, the filters, ``decision-new``), the form
(``decision-form``), and a decision's page: its status, source, links with the
issue autocomplete, and "Supersede with...".
"""

from __future__ import annotations

from playwright.sync_api import Locator, Page, expect


class DecisionList:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.new = page.get_by_test_id("decision-new")
        self.rows = page.get_by_test_id("decision-row")
        self.empty = page.get_by_test_id("decision-empty")
        self.status = page.get_by_test_id("decision-filter-status")
        self.search = page.locator("#sp-decision-q")
        self.filter = page.get_by_test_id("decision-filter-submit")

    def open(self, key: str, query: str = "") -> None:
        self.page.goto(f"/projects/{key}/decisions/" + (f"?{query}" if query else ""))
        expect(self.page.locator("h1")).to_contain_text("Decisions")

    def row(self, number: int) -> Locator:
        return self.page.locator(f'[data-testid="decision-row"][data-number="{number}"]')


class DecisionForm:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.form = page.get_by_test_id("decision-form")
        self.title = page.get_by_test_id("decision-title-input")
        self.statement = page.get_by_test_id("decision-statement-input")
        self.source = page.get_by_test_id("decision-source-input")
        self.source_note = page.get_by_test_id("decision-form-source")
        self.save = page.get_by_test_id("decision-save")

    def record(self, title: str, statement: str) -> None:
        self.title.fill(title)
        self.statement.fill(statement)
        self.save.click()


class DecisionPage:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.body = page.get_by_test_id("decision-page")
        self.title = page.get_by_test_id("decision-title")
        self.status = self.body.get_by_test_id("decision-status").first
        self.source = page.get_by_test_id("decision-source")
        self.links = page.get_by_test_id("decision-link")
        self.link_type = page.get_by_test_id("decision-link-type")
        self.link_target = page.get_by_test_id("decision-link-target")
        self.link_add = page.get_by_test_id("decision-link-add")
        self.supersede_toggle = page.get_by_test_id("decision-supersede-toggle")
        self.supersede_by = page.get_by_test_id("decision-supersede-by")
        self.supersede_submit = page.get_by_test_id("decision-supersede-submit")
        self.superseded_by = page.get_by_test_id("decision-superseded-by")
        self.supersedes = page.get_by_test_id("decision-supersedes")
        self.notice = page.get_by_test_id("decision-notice")

    def open(self, key: str, number: int) -> None:
        self.page.goto(f"/projects/{key}/decisions/{number}/")
        expect(self.body).to_be_visible()

    def wait_ready(self) -> None:
        self.page.wait_for_function("() => window.Alpine !== undefined")

    def pick_suggestion(self, field: Locator, typed: str, label: str) -> None:
        """Type into an autocomplete field and pick the suggestion containing *label*."""
        field.click()
        self.page.keyboard.type(typed, delay=30)
        option = self.page.get_by_role("option").filter(has_text=label).first
        expect(option).to_be_visible()
        option.click()
