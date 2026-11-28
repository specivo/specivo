"""E2E: time an agent logged carries a badge, the "Logged by" filter, and people's hours shown apart.

The admin logs two hours in their own session (a person's time) and one hour
through an API key (marked "API" with the client name). The project's time
list shows the badge and the split total and filters by who logged; the issue
counts only people's hours as spent and shows the agents' hour beside them.
Checked at 1440 px and at 390 px.
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project, unique_key, wait_for_alpine
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.test_form_control_sizing import _check

pytestmark = [pytest.mark.e2e]

_NO_PAGE_SCROLL = "() => document.documentElement.scrollWidth <= window.innerWidth + 1"


def _activity_id(api: httpx.Client) -> int:
    resp = api.get("/api/v1/time-entries/activities/")
    assert resp.status_code == 200, resp.text
    return next(a["id"] for a in resp.json() if a["name"] == "Development")


@pytest.fixture
def logged(api_client: httpx.Client, e2e_server: str) -> dict:
    project = create_project(api_client, prefix="TSE")
    issue = create_issue(api_client, project["key"], "Calibrate the flow meter")
    activity = _activity_id(api_client)
    body = {"issue_id": issue["id"], "activity_id": activity, "spent_on": "2026-11-20"}
    url = f"/api/v1/projects/{project['key']}/time-entries/"

    resp = api_client.post(url, json={**body, "hours": "2", "comments": "tse-person"})
    assert resp.status_code == 201, resp.text
    assert resp.json()["source"] == "manual"

    key = api_client.post("/api/v1/my/api-keys/", json={"name": f"tse {unique_key()}"})
    assert key.status_code == 201, key.text
    headers = {"Authorization": f"Bearer {key.json()['raw_key']}", "User-Agent": "e2e-agent/1.0"}
    with httpx.Client(base_url=e2e_server, headers=headers, timeout=30) as agent:
        resp = agent.post(url, json={**body, "hours": "1", "comments": "tse-agent"})
    assert resp.status_code == 201, resp.text
    assert (resp.json()["source"], resp.json()["client_name"]) == ("api", "e2e-agent")
    return {"project": project, "issue": issue}


@pytest.mark.parametrize("width", [1440, 390])
def test_time_list_badge_filter_and_split(admin_page: Page, logged: dict, width: int) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.set_viewport_size({"width": width, "height": 900})
    admin_page.goto(f"/projects/{logged['project']['key']}/time-entries/")

    rows = admin_page.get_by_test_id("time-row")
    expect(rows).to_have_count(2)
    badge = admin_page.get_by_test_id("time-agent-badge")
    expect(badge).to_have_count(1)
    expect(badge).to_have_text("API · e2e-agent")
    expect(rows.filter(has_text="tse-agent").get_by_test_id("time-agent-badge")).to_be_visible()
    expect(admin_page.get_by_test_id("time-summary-split")).to_contain_text("people 2.00h")
    expect(admin_page.get_by_test_id("time-summary-split")).to_contain_text("agents (logged) 1.00h")
    assert admin_page.evaluate(_NO_PAGE_SCROLL), "the time list scrolls sideways"

    admin_page.get_by_test_id("time-filter-logged-by").select_option("agents")
    admin_page.get_by_test_id("time-filters").get_by_role("button", name="Filter").click()
    admin_page.wait_for_url("**logged_by=agents**")
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("tse-agent")

    admin_page.get_by_test_id("time-filter-logged-by").select_option("people")
    admin_page.get_by_test_id("time-filters").get_by_role("button", name="Filter").click()
    admin_page.wait_for_url("**logged_by=people**")
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("tse-person")
    tracker.assert_no_errors()


def test_time_list_filter_row_lines_up(admin_page: Page, logged: dict) -> None:
    admin_page.set_viewport_size({"width": 1440, "height": 900})
    _check(admin_page, f"/projects/{logged['project']['key']}/time-entries/")


@pytest.mark.parametrize("width", [1440, 390])
def test_issue_counts_people_hours_and_shows_agents_apart(admin_page: Page, logged: dict, width: int) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.set_viewport_size({"width": width, "height": 900})
    admin_page.goto(f"/issue/{logged['issue']['key']}/")
    wait_for_alpine(admin_page)

    expect(admin_page.get_by_test_id("sidebar-time-logged")).to_have_text("2.0h")
    expect(admin_page.get_by_test_id("sidebar-agent-time-logged")).to_contain_text("1.0h agents (logged)")

    admin_page.locator("a.activity-tab[data-tab='time']").click()
    expect(admin_page.get_by_test_id("time-tab-people-hours")).to_contain_text("2.00h")
    expect(admin_page.get_by_test_id("time-tab-agent-hours")).to_have_text("1.00h")
    expect(admin_page.get_by_test_id("time-tab-table").get_by_test_id("time-agent-badge")).to_have_text(
        "API · e2e-agent"
    )
    assert admin_page.evaluate(_NO_PAGE_SCROLL), "the issue page scrolls sideways"
    tracker.assert_no_errors()
