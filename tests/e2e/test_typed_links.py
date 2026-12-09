"""E2E: adding a typed link from a wiki page's Links block with the keyboard, then removing it from the issue.

The admin opens "Linked from" on a page, types into the target field, picks
the issue from the suggestions with the arrow keys and Enter, keeps the type
``documents`` and submits with Enter; the block comes back with the link. The
issue's Links block lists it; Remove takes it away, with no page reload.
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]


@pytest.fixture
def linked_items(api_client: httpx.Client) -> dict:
    project = create_project(api_client, prefix="TLE")
    key = project["key"]
    issue = create_issue(api_client, key, "Settle refunds nightly")
    resp = api_client.post(f"/api/v1/projects/{key}/wiki/", json={"title": "Refund flow", "text": "How refunds run."})
    assert resp.status_code == 201, resp.text
    return {"key": key, "issue": issue, "slug": resp.json()["slug"]}


def test_add_with_the_keyboard_and_remove_from_the_issue(admin_page: Page, linked_items: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    key, issue = linked_items["key"], linked_items["issue"]
    admin_page.goto(f"/projects/{key}/wiki/{linked_items['slug']}/")
    summary = admin_page.locator(".sp-linked-from-summary", has_text="Linked from")
    summary.focus()
    admin_page.keyboard.press("Enter")
    block = admin_page.locator("#wiki-backlinks")
    form = block.get_by_test_id("typed-link-form")
    expect(form).to_be_visible()
    admin_page.evaluate("window.__noReload = true")

    field = form.get_by_test_id("typed-link-target")
    field.focus()
    field.press_sequentially("Settle refunds")
    option = form.locator(".sp-ac-row", has_text=issue["key"])
    expect(option).to_be_visible()
    # Only the issue matches (the page's title does not): it is the active row, and Enter picks it.
    expect(form.locator(".sp-ac-row-active")).to_contain_text(issue["key"])
    admin_page.keyboard.press("Enter")
    expect(field).to_have_value(issue["key"])
    admin_page.keyboard.press("Tab")
    expect(form.get_by_test_id("typed-link-type")).to_be_focused()
    expect(form.get_by_test_id("typed-link-type")).to_have_value("documents")
    admin_page.keyboard.press("Tab")
    expect(form.get_by_test_id("typed-link-add")).to_be_focused()
    admin_page.keyboard.press("Enter")

    row = block.get_by_test_id("typed-link-row")
    expect(row).to_have_count(1)
    expect(row).to_contain_text(issue["key"])
    expect(block).to_contain_text("Linked.")
    assert admin_page.evaluate("window.__noReload") is True

    admin_page.goto(f"/issue/{issue['key']}/")
    admin_page.locator(".activity-tab", has_text="Relations").click()
    mentions = admin_page.locator("#issue-mentions")
    row = mentions.get_by_test_id("typed-link-row")
    expect(row).to_contain_text("Refund flow")
    row.get_by_test_id("typed-link-remove").focus()
    admin_page.keyboard.press("Enter")
    expect(mentions).to_contain_text("Link removed.")
    expect(mentions.get_by_test_id("typed-link-row")).to_have_count(0)
    tracker.assert_no_errors()
