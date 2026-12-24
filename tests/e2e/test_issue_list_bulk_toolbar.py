"""E2E: the issue list's bulk date toolbar and the list's layout at desktop and phone width.

The toolbar (``pages/issues/list.html``, ``frontend/js/modules/issue-bulk-dates.js``)
shows only while a row is ticked, announces the count in a live region outside
it, and keeps its fields on one bottom-aligned line on desktop and the two
dates on one row on a phone. Issue keys never wrap, and the List/Board switch
fills its row on a phone. The preview dialog it opens is covered by
``test_reschedule_preview.py``.
"""

from __future__ import annotations

from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Browser, BrowserContext, Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.conftest import VIEWPORTS
from tests.e2e.pages.reschedule_preview import ReschedulePreview

pytestmark = [pytest.mark.e2e]

SUBJECTS = ("Homepage hero refresh", "Pricing page copy review", "Contact form spam filter review")
WHERE = "The date fields are above the table."


@pytest.fixture
def project(api_client: httpx.Client) -> tuple[str, list[str]]:
    """A project with three dated issues; returns its key and the issue keys.

    Keys like ACME1A2B3-1 and subjects of a few words squeeze the key column at
    375px enough that a key could break before nowrap.
    """
    key = create_project(api_client, prefix="ACME")["key"]
    issues = [
        create_issue(api_client, key, subject, start_date="2026-12-01", due_date="2026-12-05")["key"]
        for subject in SUBJECTS
    ]
    return key, issues


def _page_at(browser: Browser, server: str, cookies: list[dict], viewport: str) -> tuple[Page, BrowserContext]:
    context = browser.new_context(base_url=server, viewport=VIEWPORTS[viewport])
    context.add_cookies(cookies)
    return context.new_page(), context


@pytest.fixture
def desktop(browser: Browser, e2e_server: str, _admin_auth) -> Iterator[ReschedulePreview]:
    page, context = _page_at(browser, e2e_server, _admin_auth[1], "desktop")
    yield ReschedulePreview(page)
    context.close()


@pytest.fixture
def mobile(browser: Browser, e2e_server: str, _admin_auth) -> Iterator[ReschedulePreview]:
    page, context = _page_at(browser, e2e_server, _admin_auth[1], "mobile")
    yield ReschedulePreview(page)
    context.close()


def _box(page: Page, selector: str) -> dict[str, float]:
    box = page.locator(selector).first.bounding_box()
    assert box is not None, f"{selector} is not rendered"
    return box


def test_the_toolbar_is_hidden_until_a_row_is_ticked(
    desktop: ReschedulePreview, project: tuple[str, list[str]]
) -> None:
    key, issues = project
    page = desktop.page
    desktop.open_list(key)
    expect(desktop.bulk_form).to_be_hidden()
    expect(desktop.bulk_live).to_have_text("")

    desktop.select(issues[0])
    expect(desktop.bulk_form).to_be_visible()
    expect(desktop.bulk_count).to_have_text("1 issue selected")
    # The first tick says where the toolbar is.
    expect(desktop.bulk_live).to_have_text(f"1 issue selected {WHERE}")

    desktop.select(issues[1])
    expect(desktop.bulk_count).to_have_text("2 issues selected")
    expect(desktop.bulk_live).to_have_text("2 issues selected")

    page.locator(f'input[name="issue"][value="{issues[0]}"]').uncheck()
    page.locator(f'input[name="issue"][value="{issues[1]}"]').uncheck()
    expect(desktop.bulk_form).to_be_hidden()
    expect(desktop.bulk_live).to_have_text("No issues selected")

    # Select all shows it with every row, and clearing it hides it again.
    select_all = page.locator('input[data-select-all="issue"]')
    select_all.check()
    expect(desktop.bulk_count).to_have_text("3 issues selected")
    expect(desktop.bulk_live).to_have_text(f"3 issues selected {WHERE}")
    select_all.uncheck()
    expect(desktop.bulk_form).to_be_hidden()
    expect(desktop.bulk_live).to_have_text("No issues selected")


def test_new_rows_hide_the_toolbar_and_keep_focus_on_the_list(
    desktop: ReschedulePreview, project: tuple[str, list[str]]
) -> None:
    """A swap of the rows drops their ticks: the toolbar goes, its error is cleared, focus stays near."""
    key, issues = project
    page = desktop.page
    desktop.open_list(key)
    desktop.select(issues[0])
    page.locator("#sp-bulk-start").focus()
    desktop.bulk_submit.click()  # no date: the error shows
    expect(page.get_by_test_id("bulk-dates-error")).to_have_text("Enter a start date, a due date or both.")
    page.locator("#sp-bulk-start").focus()
    page.evaluate(
        """(key) => htmx.ajax('GET', '/partials/issues/table/?project_key=' + key,
                              {target: '#issue-table-body', swap: 'innerHTML'})""",
        key,
    )
    expect(desktop.bulk_form).to_be_hidden()
    expect(desktop.bulk_live).to_have_text("No issues selected")
    expect(page.get_by_test_id("bulk-dates-error")).to_have_text("")
    expect(page.locator('input[data-select-all="issue"]')).to_be_focused()


def test_the_toolbar_is_one_bottom_aligned_line_on_desktop(
    desktop: ReschedulePreview, project: tuple[str, list[str]]
) -> None:
    key, issues = project
    page = desktop.page
    desktop.open_list(key)
    desktop.select(issues[0])
    expect(desktop.bulk_form).to_be_visible()

    count = _box(page, '[data-testid="bulk-dates-count"]')
    start = _box(page, "#sp-bulk-start")
    due = _box(page, "#sp-bulk-due")
    button = _box(page, '[data-testid="bulk-dates-submit"]')

    def bottom(b: dict[str, float]) -> float:
        return b["y"] + b["height"]

    # One line: everything shares the inputs' bottom edge, left to right.
    for other in (count, due, button):
        assert abs(bottom(other) - bottom(start)) <= 1, (other, start)
    assert count["x"] + count["width"] <= start["x"] < due["x"] < button["x"]
    # The count text sits beside the inputs, not on the labels' line.
    assert count["y"] >= start["y"] - 1


def test_the_toolbar_fits_a_phone(mobile: ReschedulePreview, project: tuple[str, list[str]]) -> None:
    key, issues = project
    page = mobile.page
    width = VIEWPORTS["mobile"]["width"]
    mobile.open_list(key)
    expect(mobile.bulk_form).to_be_hidden()
    mobile.select(issues[0])
    expect(mobile.bulk_form).to_be_visible()

    start = _box(page, "#sp-bulk-start")
    due = _box(page, "#sp-bulk-due")
    button = _box(page, '[data-testid="bulk-dates-submit"]')
    # The two dates share a row, inside the viewport; the button is under them.
    assert abs(start["y"] - due["y"]) <= 1
    assert start["x"] >= 0 and due["x"] + due["width"] <= width
    assert button["y"] >= start["y"] + start["height"]
    assert button["x"] + button["width"] <= width
    assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")


def test_issue_keys_never_wrap_on_a_phone(mobile: ReschedulePreview, project: tuple[str, list[str]]) -> None:
    key, issues = project
    mobile.open_list(key)
    lines = mobile.page.evaluate(
        """() => Array.from(document.querySelectorAll('table.issue-table tbody a[href*="/issue/"]:first-of-type'))
            .filter(a => /^[A-Z0-9]+-[0-9]+$/.test(a.textContent.trim()))
            .map(a => ({key: a.textContent.trim(), lines: a.getClientRects().length}))"""
    )
    assert len(lines) == len(issues), lines
    assert all(row["lines"] == 1 for row in lines), lines


def test_the_view_switch_fills_its_row_on_a_phone(mobile: ReschedulePreview, project: tuple[str, list[str]]) -> None:
    key, _issues = project
    page = mobile.page
    mobile.open_list(key)
    # The List/Board switch fills its row: no empty strip beside the buttons.
    gap = page.evaluate(
        """() => {
            const bar = document.querySelector('.view-toggle');
            const btns = Array.from(bar.querySelectorAll('.view-toggle-btn'));
            const inner = bar.getBoundingClientRect();
            const first = btns[0].getBoundingClientRect(), last = btns[btns.length - 1].getBoundingClientRect();
            return {left: first.left - inner.left, right: inner.right - last.right};
        }"""
    )
    assert gap["left"] <= 4 and gap["right"] <= 4, gap
