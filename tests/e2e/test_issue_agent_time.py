"""E2E: measured agent time on the issue page (Time tab block and AI usage tab), on a desktop and a phone.

Usage with measured active time arrives through the ingest endpoint, as from
the reporter: one session on the parent issue and one on its sub-issue,
overlapping by half an hour.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project, unique_key
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]


def _record(issue_key: str, day: datetime, start_hour: int, session: str) -> dict:
    start = day.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    end = start + timedelta(hours=1)
    return {
        "idempotency_key": unique_key("agent-time-"),
        "tool": "claude-code",
        "provider": "anthropic",
        "model": "claude-sonnet-4-5",
        "session_id": session,
        "usage_date": start.date().isoformat(),
        "tokens": {"input": 1000, "output": 200},
        "active_time_version": 1,
        "active_seconds": 3600,
        "active_spans": [[start.isoformat(), end.isoformat()]],
        "attribution": {"issue_ref": issue_key},
    }


@pytest.fixture
def issues(api_client: httpx.Client) -> tuple[dict, dict]:
    project = create_project(api_client, prefix="AGT")
    parent = create_issue(api_client, project["key"], "Ship the importer")
    child = create_issue(api_client, project["key"], "Map the fields", parent_id=parent["id"])
    day = datetime.now(UTC) - timedelta(days=1)
    body = {
        "schema": "specivo.ai-usage.v1",
        "client": {"name": "e2e", "version": "1.0.0"},
        # Parent 08:00-09:00, sub-issue 08:30-09:30: 1 h 30 min wall clock, 2 h agent time.
        "records": [_record(parent["key"], day, 8, unique_key("s-")), _record(child["key"], day, 8, unique_key("s-"))],
    }
    body["records"][1]["active_spans"] = [
        [
            day.replace(hour=8, minute=30, second=0, microsecond=0).isoformat(),
            day.replace(hour=9, minute=30, second=0, microsecond=0).isoformat(),
        ]
    ]
    resp = api_client.post("/api/v1/ai-usage/ingest/", json=body)
    assert resp.status_code == 200, resp.text
    assert all(r["status"] == "created" for r in resp.json()["results"]), resp.text
    return parent, child


def test_time_tab_block_and_sub_issue_switch(admin_page: Page, issues: tuple[dict, dict]) -> None:
    parent, _child = issues
    console = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/issue/{parent['key']}/#time")
    block = admin_page.get_by_test_id("agent-time-block")
    expect(block).to_be_visible()
    expect(block.get_by_test_id("agent-time-wall")).to_have_text("1 h 30 min")
    expect(block.get_by_test_id("agent-time-sum")).to_have_text("2 h")
    expect(block.get_by_test_id("agent-time-sessions")).to_have_text("2")

    url = admin_page.url
    block.get_by_test_id("agent-time-sub-off").click()
    expect(admin_page.get_by_test_id("agent-time-wall")).to_have_text("1 h")
    expect(admin_page.get_by_test_id("agent-time-sub-off")).to_have_attribute("aria-current", "true")
    expect(admin_page.locator("#agent-time-title")).to_be_focused()
    assert admin_page.url == url  # swapped in place

    admin_page.get_by_test_id("agent-time-usage-link").click()
    panel = admin_page.get_by_test_id("ai-usage-tab-panel")
    expect(panel.get_by_test_id("aiu-issue-wall")).to_have_text("1 h 30 min")
    expect(panel.get_by_test_id("aiu-issue-agent-sum")).to_have_text("2 h")
    console.assert_no_errors()


def test_block_on_a_phone(admin_page: Page, issues: tuple[dict, dict]) -> None:
    parent, _child = issues
    admin_page.set_viewport_size({"width": 390, "height": 844})
    admin_page.goto(f"/issue/{parent['key']}/#time")
    block = admin_page.get_by_test_id("agent-time-block")
    expect(block.get_by_test_id("agent-time-wall")).to_have_text("1 h 30 min")
    expect(block.get_by_test_id("agent-time-scope")).to_be_visible()
    box = block.bounding_box()
    assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390
    assert admin_page.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 0

    admin_page.goto(f"/issue/{parent['key']}/#ai-usage")
    kpis = admin_page.get_by_test_id("aiu-issue-kpis")
    expect(kpis.get_by_test_id("aiu-issue-wall")).to_have_text("1 h 30 min")
    assert admin_page.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 0
