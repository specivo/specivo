"""Page Object Model for the reschedule preview dialog and the date controls that open it.

The dialog (``pages/_reschedule_preview.html``) is shared by the issue page's
sidebar dates and conflict notice, the issue edit form and the issue list's
bulk date form.
"""

from __future__ import annotations

from playwright.sync_api import Locator, Page, expect


class ReschedulePreview:
    def __init__(self, page: Page) -> None:
        self.page = page
        self.dialog = page.get_by_test_id("reschedule-dialog")
        self.title = self.dialog.locator("#sp-rsp-title")
        self.status = page.get_by_test_id("reschedule-status")
        self.plan = page.get_by_test_id("reschedule-plan")
        self.apply = page.get_by_test_id("reschedule-apply")
        self.only = page.get_by_test_id("reschedule-only")
        self.cancel = page.get_by_test_id("reschedule-cancel")
        # Issue page
        self.start_input = page.get_by_test_id("issue-start-date")
        self.due_input = page.get_by_test_id("issue-due-date")
        self.conflict = page.get_by_test_id("schedule-conflict")
        self.fix = page.get_by_test_id("schedule-fix")
        # Issue list
        self.bulk_form = page.get_by_test_id("bulk-dates")
        self.bulk_submit = page.get_by_test_id("bulk-dates-submit")
        self.bulk_count = page.get_by_test_id("bulk-dates-count")
        self.bulk_live = page.get_by_test_id("bulk-dates-live")
        # Edit form
        self.stale = page.get_by_test_id("issue-form-stale")
        # The page notice after a reload (base.html, modules/page-notice.js)
        self.notice_live = page.get_by_test_id("page-notice-live")
        self.notice_text = page.get_by_test_id("page-notice-text")
        self.notice_close = page.get_by_test_id("page-notice-close")

    # --- the issue page ------------------------------------------------

    def open_issue(self, key: str) -> None:
        self.page.goto(f"/issue/{key}/")
        self.page.wait_for_function("() => window.Alpine !== undefined")

    def change_due(self, iso: str) -> None:
        """Type the due date and commit it with Enter (the sidebar asks on Enter or on leaving the field)."""
        self.due_input.fill(iso)
        self.due_input.press("Enter")

    def change_start(self, iso: str) -> None:
        self.start_input.fill(iso)
        self.start_input.press("Enter")

    # --- the dialog ----------------------------------------------------

    def expect_open(self) -> None:
        expect(self.dialog).to_be_visible()
        expect(self.plan).to_be_visible()

    def expect_closed(self) -> None:
        expect(self.dialog).to_be_hidden()

    def row(self, key: str) -> Locator:
        return self.dialog.locator(f'tr[data-issue="{key}"]')

    def start_cell(self, key: str) -> Locator:
        return self.row(key).get_by_test_id("reschedule-start")

    def due_cell(self, key: str) -> Locator:
        return self.row(key).get_by_test_id("reschedule-due")

    def apply_and_wait(self) -> None:
        with self.page.expect_response(lambda r: "/api/v1/scheduling/apply/" in r.url) as resp:
            self.apply.click()
        assert resp.value.status == 200, resp.value.text()

    def apply_and_reload(self) -> None:
        """Apply, and wait for the page's own reload that follows a successful apply."""
        with self.page.expect_navigation():
            self.apply_and_wait()

    # --- the confirmation after the reload ------------------------------

    def expect_notice(self, text: str) -> None:
        """The reloaded page shows *text* and reads it out from its polite live region."""
        expect(self.notice_text).to_be_visible()
        expect(self.notice_text).to_have_text(text)
        expect(self.notice_live).to_have_text(text)

    def expect_no_notice(self) -> None:
        expect(self.notice_text).to_be_hidden()
        expect(self.notice_live).to_have_text("")

    # --- the edit form -------------------------------------------------

    def open_edit(self, key: str) -> None:
        self.page.goto(f"/issue/{key}/edit/")
        self.page.wait_for_function("() => window.Alpine !== undefined")

    def save_edit(self) -> None:
        self.page.locator(".form-actions .sp-btn-primary").click()

    # --- the issue list ------------------------------------------------

    def open_list(self, project_key: str) -> None:
        self.page.goto(f"/projects/{project_key}/issues/?view=list&status=all")
        self.page.wait_for_function("() => window.Alpine !== undefined")

    def select(self, key: str) -> None:
        self.page.locator(f'input[name="issue"][value="{key}"]').check()

    def bulk_dates(self, start: str = "", due: str = "") -> None:
        if start:
            self.bulk_form.locator('input[name="start_date"]').fill(start)
        if due:
            self.bulk_form.locator('input[name="due_date"]').fill(due)
        self.bulk_submit.click()
