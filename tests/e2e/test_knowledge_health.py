"""Review stale pages and link documentation with the guarded no-AI browser."""

from pathlib import Path

import httpx
import pytest
from playwright.sync_api import BrowserContext, Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.test_knowledge_no_ai import (  # noqa: F401
    ai_calls,
    guarded_api,
    guarded_context,
    no_ai_server,
    no_default_model,
)

pytestmark = pytest.mark.e2e


def _patch_issue(api: httpx.Client, issue: dict, **change: object) -> dict:
    response = api.patch(f"/api/v1/issues/{issue['key']}/", json={"lock_version": issue["lock_version"], **change})
    assert response.status_code == 200, response.text
    return response.json()


def test_review_and_link(request: pytest.FixtureRequest) -> None:
    browser: BrowserContext = request.getfixturevalue("guarded_context")
    api: httpx.Client = request.getfixturevalue("guarded_api")
    ai_marker: Path = request.getfixturevalue("ai_calls")
    key = create_project(api, prefix="KHE")["key"]
    issue = create_issue(api, key, "Export invoice data")
    tracker = issue["tracker"]["name"]
    settings = api.patch(
        f"/api/v1/projects/{key}/",
        json={"knowledge_health": {"stale_page": {"grace_days": 0}, "resolved_without_docs": {"trackers": [tracker]}}},
    )
    assert settings.status_code == 200, settings.text
    wiki = api.post(f"/api/v1/projects/{key}/wiki/", json={"title": "Invoice export", "text": "Export a CSV."})
    assert wiki.status_code == 201, wiki.text
    slug = wiki.json()["slug"]
    done = create_issue(api, key, "Publish CSV format")
    page = browser.new_page()
    page.goto(f"/issue/{done['key']}/")
    status = page.get_by_label("Status", exact=True)
    resolved = int(status.locator("option", has_text="Resolved").get_attribute("value"))
    done = _patch_issue(api, done, status_id=resolved)
    report = f"/projects/{key}/knowledge-health/"
    page.goto(f"{report}?rule=resolved_without_docs")
    row = page.get_by_test_id("knowledge-health-finding").filter(has_text=done["subject"])
    row.get_by_text("Link a page", exact=True).click()
    row.get_by_test_id("knowledge-docs-page").fill(f"wiki:{key}/{slug}")
    row.get_by_role("button", name="Add link").click()
    expect(row).to_have_count(0)
    page.reload()
    expect(row).to_have_count(0)

    _patch_issue(api, done, subject="Revise CSV format")
    page.goto(report)
    stale = page.get_by_test_id("knowledge-health-finding").filter(has_text="Invoice export")
    review = stale.locator("summary", has_text="Mark as reviewed")
    review.click()
    stale.get_by_role("button", name="Mark as reviewed").click()
    expect(stale).to_have_count(0)

    wiki_path = f"/projects/{key}/wiki/{slug}/"
    page.goto(wiki_path)
    banner = page.get_by_test_id("wiki-stale-banner")
    expect(banner).to_have_count(0)
    refreshed = api.get(f"/api/v1/issues/{done['key']}/").json()
    _patch_issue(api, refreshed, subject="Revise receipt columns")
    page.reload()
    expect(banner).to_be_visible()
    banner.get_by_role("button", name="Mark as reviewed").click()
    expect(banner).to_have_count(0)
    page.reload()
    expect(banner).to_have_count(0)
    assert not ai_marker.exists()


def test_settings_and_report_pagination(admin_page: Page, api_client: httpx.Client) -> None:
    key = create_project(api_client, prefix="KHP")["key"]
    admin_page.goto(f"/projects/{key}/settings/")
    admin_page.get_by_role("link", name="Knowledge health", exact=True).last.click()
    section = admin_page.locator("#sp-knowledge-health-settings")
    section.get_by_label("Days before a page can become stale").fill("4")
    section.get_by_role("button", name="Save", exact=True).click()
    expect(section.get_by_role("status")).to_have_text("Saved successfully.")
    admin_page.reload()
    admin_page.get_by_role("link", name="Knowledge health", exact=True).last.click()
    expect(section.get_by_label("Days before a page can become stale")).to_have_value("4")

    for title in ("Supplier report", "Warehouse notes"):
        response = api_client.post(f"/api/v1/projects/{key}/wiki/", json={"title": title, "text": "Draft outline."})
        assert response.status_code == 201, response.text
    admin_page.goto(f"/projects/{key}/knowledge-health/?rule=orphan_page&per_page=1")
    rows = admin_page.get_by_test_id("knowledge-health-finding")
    expect(rows).to_have_count(1)
    first_title = rows.get_by_role("heading").inner_text()
    admin_page.evaluate("window.__samePage = true")
    admin_page.get_by_role("link", name="Next page").click()
    expect(rows.get_by_role("heading")).not_to_have_text(first_title)
    assert admin_page.evaluate("window.__samePage") is True
