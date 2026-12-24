"""E2E tests for the issue page tab row as a WAI-ARIA tablist.

The open tab is exposed through ``aria-selected`` (not only its colour), each
panel is named by its tab, only the open tab is in the Tab order, and the
arrow, Home and End keys move focus along the row; Enter or Space opens the
focused tab (manual activation, since most panels load when first opened).
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]


@pytest.fixture
def issue_ref(api_client: httpx.Client) -> str:
    proj = create_project(api_client, prefix="TAB")
    return create_issue(api_client, proj["key"], "Tab keyboard issue")["key"]


def _tab(page: Page, name: str) -> Locator:
    return page.locator(f'.activity-tabs-header [role="tab"][data-tab="{name}"]')


def _focused_tab(page: Page) -> str | None:
    return page.evaluate("() => document.activeElement && document.activeElement.getAttribute('data-tab')")


def test_tabs_expose_roles_and_the_open_tab(admin_page: Page, issue_ref: str) -> None:
    """The row is a named tablist; every tab controls a panel that it labels; Activity is selected."""
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/issue/{issue_ref}/")
    tablist = admin_page.get_by_role("tablist", name="Issue sections")
    expect(tablist).to_be_visible()

    tabs = tablist.get_by_role("tab")
    names = tabs.evaluate_all("els => els.map(e => e.getAttribute('data-tab'))")
    assert names[0] == "activity"
    assert {"relations", "attachments"} <= set(names)
    for name in names:
        tab = _tab(admin_page, name)
        panel_id = tab.get_attribute("aria-controls")
        assert panel_id, name
        panel = admin_page.locator(f"#{panel_id}")
        expect(panel).to_have_attribute("role", "tabpanel")
        # The panel is named by the tab's label alone, without its count.
        expect(panel).to_have_attribute("aria-labelledby", f"{tab.get_attribute('id')}-label")
        selected = "true" if name == "activity" else "false"
        expect(tab).to_have_attribute("aria-selected", selected)
        expect(tab).to_have_attribute("tabindex", "0" if name == "activity" else "-1")

    expect(admin_page.get_by_role("tabpanel", name="Activity", exact=True)).to_be_visible()
    # The bindings, not only the server markup: a deep link moves the state.
    admin_page.goto(f"/issue/{issue_ref}/#relations")
    expect(_tab(admin_page, "relations")).to_have_attribute("aria-selected", "true")
    expect(_tab(admin_page, "relations")).to_have_attribute("tabindex", "0")
    expect(_tab(admin_page, "activity")).to_have_attribute("aria-selected", "false")
    expect(_tab(admin_page, "activity")).to_have_attribute("tabindex", "-1")
    tracker.assert_no_errors()


def test_arrow_home_end_move_focus_and_enter_opens(admin_page: Page, issue_ref: str) -> None:
    """Arrows move focus without opening; Enter and Space open; Home, End and wrapping work."""
    admin_page.goto(f"/issue/{issue_ref}/")
    names = admin_page.locator('.activity-tabs-header [role="tab"]').evaluate_all(
        "els => els.map(e => e.getAttribute('data-tab'))"
    )
    _tab(admin_page, "activity").focus()

    admin_page.keyboard.press("ArrowRight")
    assert _focused_tab(admin_page) == names[1]
    # Manual activation: focus alone leaves Activity open.
    expect(_tab(admin_page, "activity")).to_have_attribute("aria-selected", "true")

    admin_page.keyboard.press("Enter")
    expect(_tab(admin_page, names[1])).to_have_attribute("aria-selected", "true")
    expect(_tab(admin_page, names[1])).to_have_attribute("tabindex", "0")
    expect(_tab(admin_page, "activity")).to_have_attribute("aria-selected", "false")
    expect(_tab(admin_page, "activity")).to_have_attribute("tabindex", "-1")
    expect(admin_page.locator("#issue-activity-tab")).to_be_hidden()
    assert admin_page.url.endswith(f"#{names[1]}")

    admin_page.keyboard.press("End")
    assert _focused_tab(admin_page) == names[-1]
    admin_page.keyboard.press("ArrowRight")
    assert _focused_tab(admin_page) == names[0]
    admin_page.keyboard.press("ArrowLeft")
    assert _focused_tab(admin_page) == names[-1]
    admin_page.keyboard.press("Home")
    assert _focused_tab(admin_page) == names[0]

    admin_page.keyboard.press("End")
    admin_page.keyboard.press("Space")
    last = _tab(admin_page, names[-1])
    expect(last).to_have_attribute("aria-selected", "true")
    expect(admin_page.locator(f"#{last.get_attribute('aria-controls')}")).to_be_visible()


def test_tab_key_leaves_the_row_from_the_open_tab(admin_page: Page, issue_ref: str) -> None:
    """Only the open tab is a Tab stop: Tab from it goes to its panel, not to the next tab."""
    admin_page.goto(f"/issue/{issue_ref}/#relations")
    relations = _tab(admin_page, "relations")
    expect(relations).to_have_attribute("aria-selected", "true")
    relations.focus()
    admin_page.keyboard.press("Tab")
    focused_id = admin_page.evaluate("() => document.activeElement.id")
    assert focused_id == "issue-relations-tab"


def test_tab_stop_follows_focus_and_returns_to_the_open_tab(admin_page: Page, issue_ref: str) -> None:
    """After arrowing to a closed tab, Tab leaves the row; coming back lands on the open tab."""
    admin_page.goto(f"/issue/{issue_ref}/#relations")
    relations = _tab(admin_page, "relations")
    expect(relations).to_have_attribute("aria-selected", "true")
    relations.focus()
    admin_page.keyboard.press("ArrowLeft")
    moved_to = _focused_tab(admin_page)
    assert moved_to and moved_to != "relations"
    expect(_tab(admin_page, moved_to)).to_have_attribute("tabindex", "0")
    admin_page.keyboard.press("Tab")
    assert admin_page.evaluate("() => document.activeElement.id") == "issue-relations-tab"
    # Focus left the row: the Tab stop is the open tab again.
    expect(relations).to_have_attribute("tabindex", "0")
    expect(_tab(admin_page, moved_to)).to_have_attribute("tabindex", "-1")
    admin_page.keyboard.press("Shift+Tab")
    assert _focused_tab(admin_page) == "relations"
