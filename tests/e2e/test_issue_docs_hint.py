"""Resolve a feature in the browser, then link its documentation or dismiss the hint."""

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project, wait_for_alpine
from tests.e2e.e2e_helpers import open_relations_tab

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("action", ["link", "dismiss"])
def test_docs_hint(admin_page: Page, api_client: httpx.Client, action: str) -> None:
    key = create_project(api_client, prefix="IDHE")["key"]
    # Set the rule to the tracker the shared issue fixture uses.
    issue = create_issue(api_client, key, "Export receipts from the billing page")
    resp = api_client.get(f"/api/v1/issues/{issue['key']}/")
    assert resp.status_code == 200, resp.text
    tracker = resp.json()["tracker"]["name"]
    resp = api_client.patch(
        f"/api/v1/projects/{key}/",
        json={"knowledge_health": {"resolved_without_docs": {"trackers": [tracker]}}},
    )
    assert resp.status_code == 200, resp.text
    resp = api_client.post(f"/api/v1/projects/{key}/wiki/", json={"title": "Receipt exports", "text": "Export a CSV."})
    assert resp.status_code == 201, resp.text
    admin_page.goto(f"/issue/{issue['key']}/")
    wait_for_alpine(admin_page)
    hint = admin_page.get_by_test_id("issue-docs-hint")
    expect(hint).to_be_hidden()
    admin_page.get_by_label("Status", exact=True).select_option(label="Resolved")
    expect(hint).to_be_visible(timeout=15_000)
    if action == "link":
        hint.get_by_text("Link a page", exact=True).click()
        hint.get_by_test_id("issue-docs-page").fill(f"wiki:{key}/{resp.json()['slug']}")
        hint.get_by_role("button", name="Add link").click()
        expect(hint).to_have_count(0)
        expect(open_relations_tab(admin_page, issue["key"]).get_by_test_id("typed-link-row")).to_contain_text(
            "Receipt exports"
        )
    else:
        hint.get_by_role("button", name="Documentation not needed").click()
        expect(hint).to_have_count(0)
        report = api_client.get(f"/api/v1/projects/{key}/knowledge-report/", params={"rules": "resolved_without_docs"})
        assert report.status_code == 200, report.text
        assert report.json()["dismissed"]["resolved_without_docs"] == 1
        admin_page.get_by_label("Status", exact=True).select_option(label="Closed")
        expect(hint).to_be_hidden()
