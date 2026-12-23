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

SUBJECTS = ("Homepage hero refresh", "Pricing page copy review", "Footer links audit")


@pytest.fixture
def project(api_client: httpx.Client) -> tuple[str, list[str]]:
    """A project with three dated issues; returns its key and the issue keys."""
    key = create_project(api_client, prefix="BLK")["key"]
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
    expect(desktop.bulk_live).to_have_text("1 issue selected")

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
    select_all.uncheck()
    expect(desktop.bulk_form).to_be_hidden()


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


def test_the_toolbar_and_the_keys_fit_a_phone(mobile: ReschedulePreview, project: tuple[str, list[str]]) -> None:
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

    # No issue key breaks over two lines.
    lines = page.evaluate(
        """() => Array.from(document.querySelectorAll('.sp-issue-list-key')).map(a => {
            const line = parseFloat(getComputedStyle(a).lineHeight) || a.getBoundingClientRect().height;
            return {key: a.textContent.trim(), lines: Math.round(a.getBoundingClientRect().height / line)};
        })"""
    )
    assert len(lines) == len(issues)
    assert all(row["lines"] == 1 for row in lines), lines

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
