"""E2E: measured agent time on the project spend report (tile, columns, total), on a desktop and a phone.

Two sessions arrive through the ingest endpoint, as from the reporter, on two
issues of one project, overlapping by half an hour: per issue one hour each,
together 1 h 30 min of wall clock and 2 h of agent time.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project, unique_key
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]


def _record(issue_key: str, start: datetime) -> dict:
    end = start + timedelta(hours=1)
    return {
        "idempotency_key": unique_key("spend-time-"),
        "tool": "claude-code",
        "provider": "anthropic",
        "model": "claude-sonnet-4-5",
        "session_id": unique_key("s-"),
        "usage_date": start.date().isoformat(),
        "tokens": {"input": 1000, "output": 200},
        "active_time_version": 1,
        "active_seconds": 3600,
        "active_spans": [[start.isoformat(), end.isoformat()]],
        "attribution": {"issue_ref": issue_key},
    }


@pytest.fixture
def project_key(api_client: httpx.Client) -> str:
    project = create_project(api_client, prefix="AST")
    first = create_issue(api_client, project["key"], "Write the parser")
    second = create_issue(api_client, project["key"], "Write the exporter")
    day = (datetime.now(UTC) - timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
    body = {
        "schema": "specivo.ai-usage.v1",
        "client": {"name": "e2e", "version": "1.0.0"},
        "records": [_record(first["key"], day), _record(second["key"], day + timedelta(minutes=30))],
    }
    resp = api_client.post("/api/v1/ai-usage/ingest/", json=body)
    assert resp.status_code == 200, resp.text
    assert all(r["status"] == "created" for r in resp.json()["results"]), resp.text
    return str(project["key"])


def test_report_shows_wall_clock_and_agent_hours(admin_page: Page, project_key: str) -> None:
    console = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{project_key}/ai-usage/report/?preset=7d&group=issue")
    tile = admin_page.get_by_test_id("spend-agent-time")
    expect(tile.get_by_test_id("spend-wall-clock")).to_have_text("1 h 30 min")
    expect(tile.get_by_test_id("spend-agent-sum")).to_contain_text("2 h")

    table = admin_page.get_by_test_id("spend-table")
    expect(table.get_by_role("columnheader", name="Agent hours")).to_be_visible()
    expect(table.get_by_role("columnheader", name="Wall-clock hours")).to_be_visible()
    rows = table.get_by_test_id("spend-row")
    expect(rows).to_have_count(2)
    for i in range(2):
        expect(rows.nth(i).get_by_test_id("spend-wall-hours")).to_have_text("1.00")
    total = table.locator("tfoot")
    # The union of both sessions, not the rows' two hours.
    expect(total.get_by_test_id("spend-wall-hours")).to_have_text("1.50")
    expect(total.get_by_test_id("spend-agent-hours")).to_have_text("2.00")
    console.assert_no_errors()


def test_report_on_a_phone(admin_page: Page, project_key: str) -> None:
    admin_page.set_viewport_size({"width": 390, "height": 844})
    admin_page.goto(f"/projects/{project_key}/ai-usage/report/?preset=7d&group=issue")
    tile = admin_page.get_by_test_id("spend-agent-time")
    expect(tile.get_by_test_id("spend-wall-clock")).to_have_text("1 h 30 min")
    box = tile.bounding_box()
    assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390
    cell = admin_page.get_by_test_id("spend-table").get_by_test_id("spend-row").first.get_by_test_id("spend-wall-hours")
    expect(cell).to_have_text("1.00")
    assert admin_page.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 0
