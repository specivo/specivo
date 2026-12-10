"""Page Object Model for the glossary pages (/projects/KEY/glossary/...).

The list (``glossary-row`` per concept, the filters, ``glossary-new``), the new
concept form, and a concept's page: its names (``glossary-term`` chips, the
alias field ``glossary-alias-input`` with its dry-run count), its mentions
(``glossary-mention`` rows with Reject), Promote and the merge picker.
"""

from __future__ import annotations

from playwright.sync_api import Locator, Page, expect


class GlossaryList:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.new = page.get_by_test_id("glossary-new")
        self.rows = page.get_by_test_id("glossary-row")
        self.empty = page.get_by_test_id("glossary-empty")
        self.search = page.locator("#sp-glossary-q")
        self.show_extracted = page.get_by_test_id("glossary-show-extracted")

    def open(self, key: str, query: str = "") -> None:
        self.page.goto(f"/projects/{key}/glossary/" + (f"?{query}" if query else ""))
        expect(self.page.locator("h1")).to_contain_text("Glossary")

    def row(self, name: str) -> Locator:
        return self.rows.filter(has=self.page.get_by_role("link", name=name, exact=True))


class NewConceptForm:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.form = page.get_by_test_id("glossary-new-form")
        self.name = page.get_by_test_id("glossary-name")
        self.kind = page.locator("#sp-gn-kind")
        self.create = page.get_by_test_id("glossary-create")


class ConceptPage:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.body = page.get_by_test_id("glossary-concept")
        self.title = page.locator(".sp-glossary-title")
        self.terms = page.get_by_test_id("glossary-term")
        self.alias_input = page.get_by_test_id("glossary-alias-input")
        self.alias_match_case = page.get_by_test_id("glossary-alias-match-case")
        self.alias_count = page.get_by_test_id("glossary-alias-count")
        self.mentions = page.get_by_test_id("glossary-mention")
        self.mention_total = page.get_by_test_id("glossary-mention-total")
        self.promote = page.get_by_test_id("glossary-promote")
        self.extracted = page.get_by_test_id("glossary-extracted")
        self.merge_input = page.locator("#sp-glossary-merge-into")
        self.merge_confirm = page.get_by_test_id("glossary-merge-confirm")
        self.merge_submit = page.get_by_test_id("glossary-merge-submit")
        self.done = page.get_by_test_id("glossary-body-done")

    def open(self, key: str, concept_id: int) -> None:
        self.page.goto(f"/projects/{key}/glossary/{concept_id}/")
        expect(self.body).to_be_visible()

    def wait_ready(self) -> None:
        self.page.wait_for_function("() => window.Alpine !== undefined && window.htmx !== undefined")

    def term(self, text: str) -> Locator:
        return self.page.locator(f'[data-testid="glossary-term"][data-term="{text}"]')

    def type_alias(self, text: str) -> None:
        """Type an alias with the keyboard only, as a person would (the dry run follows the typing)."""
        self.alias_input.focus()
        self.page.keyboard.type(text, delay=20)

    def mention(self, title: str) -> Locator:
        return self.mentions.filter(has_text=title)

    def mark_no_reload(self) -> None:
        self.page.evaluate("window.__noReload = true")

    def reloaded(self) -> bool:
        return self.page.evaluate("window.__noReload") is not True
