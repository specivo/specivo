"""E2E tests for the issue detail page (/issue/{ref}/).

Covers title, description, sidebar fields, activity tab, comment form,
and attachments tab visibility.
"""

from __future__ import annotations

from datetime import date

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.issue_detail_page import IssueDetailPage

pytestmark = [pytest.mark.e2e]


# ---------------------------------------------------------------------------
# Module-scoped fixture — shared issue for read-only tests
# ---------------------------------------------------------------------------


@pytest.fixture
def issue_ref(api_client: httpx.Client) -> str:
    """Create a project and issue, return the issue display key."""
    proj = create_project(api_client, prefix="PD")
    issue = create_issue(
        api_client,
        proj["key"],
        "Detail page test issue",
        description="Test description content",
    )
    return issue["key"]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_no_console_errors(admin_page: Page, issue_ref: str) -> None:
    """Loading the issue detail page produces no JS console errors."""
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/issue/{issue_ref}/")
    admin_page.wait_for_load_state("networkidle")
    tracker.assert_no_errors()


def test_title_and_description_visible(admin_page: Page, issue_ref: str) -> None:
    """Issue subject appears in h1 and description card is visible."""
    detail = IssueDetailPage(admin_page)
    detail.navigate(issue_ref)
    detail.expect_loaded(subject="Detail page test issue")
    expect(detail.description_card).to_be_visible()


def test_activity_tab_visible(admin_page: Page, issue_ref: str) -> None:
    """Activity tab button exists on the detail page."""
    detail = IssueDetailPage(admin_page)
    detail.navigate(issue_ref)
    detail.expect_loaded()
    expect(detail.activity_tab).to_be_visible()


def test_description_history_link(admin_page: Page, issue_ref: str) -> None:
    """History link is visible in the description section."""
    detail = IssueDetailPage(admin_page)
    detail.navigate(issue_ref)
    detail.expect_loaded()
    expect(detail.history_link).to_be_visible()


def test_sidebar_status_select(admin_page: Page, issue_ref: str) -> None:
    """Status dropdown exists in the sidebar."""
    admin_page.goto(f"/issue/{issue_ref}/")
    admin_page.wait_for_load_state("networkidle")
    status_select = admin_page.locator("select[\\@change*='status_id']").first
    expect(status_select).to_be_visible(timeout=5000)


def test_sidebar_assignee_select(admin_page: Page, issue_ref: str) -> None:
    """Assignee select exists in the sidebar."""
    admin_page.goto(f"/issue/{issue_ref}/")
    admin_page.wait_for_load_state("networkidle")
    assignee_select = admin_page.locator("select[\\@change*='assigned_to_id']").first
    expect(assignee_select).to_be_visible(timeout=5000)


def test_sidebar_priority_select(admin_page: Page, issue_ref: str) -> None:
    """Priority select exists in the sidebar."""
    admin_page.goto(f"/issue/{issue_ref}/")
    admin_page.wait_for_load_state("networkidle")
    priority_select = admin_page.locator("select[\\@change*='priority_id']").first
    expect(priority_select).to_be_visible(timeout=5000)


def test_sidebar_progress_select(admin_page: Page, issue_ref: str) -> None:
    """Done ratio / progress select exists in the sidebar."""
    admin_page.goto(f"/issue/{issue_ref}/")
    admin_page.wait_for_load_state("networkidle")
    progress_select = admin_page.locator("select[\\@change*='done_ratio']").first
    expect(progress_select).to_be_visible(timeout=5000)


def test_sidebar_date_inputs(admin_page: Page, issue_ref: str) -> None:
    """Start date and due date inputs exist in the sidebar."""
    admin_page.goto(f"/issue/{issue_ref}/")
    admin_page.wait_for_load_state("networkidle")
    start_date = admin_page.locator("input[type='date'][\\@change*='start_date']").first
    due_date = admin_page.locator("input[type='date'][\\@change*='due_date']").first
    expect(start_date).to_be_visible(timeout=5000)
    expect(due_date).to_be_visible(timeout=5000)


def test_sidebar_watchers(admin_page: Page, issue_ref: str) -> None:
    """Watcher section is visible in the sidebar."""
    admin_page.goto(f"/issue/{issue_ref}/")
    admin_page.wait_for_load_state("networkidle")
    watcher = admin_page.locator(".sp-watcher-chip").first
    expect(watcher).to_be_visible(timeout=5000)


def test_comment_form_visible(admin_page: Page, issue_ref: str) -> None:
    """Comment textarea and submit button are visible."""
    detail = IssueDetailPage(admin_page)
    detail.navigate(issue_ref)
    detail.expect_loaded()
    expect(detail.comment_textarea).to_be_visible()
    expect(detail.comment_submit).to_be_visible()


def test_attachments_tab(admin_page: Page, issue_ref: str) -> None:
    """Attachments tab is clickable."""
    detail = IssueDetailPage(admin_page)
    detail.navigate(issue_ref)
    detail.expect_loaded()
    expect(detail.attachments_tab).to_be_visible()
    detail.attachments_tab.click()


def test_time_tab_loads_its_entries_when_opened(admin_page: Page, api_client: httpx.Client) -> None:
    """The page carries the Time tab's count only; the entries arrive when the tab is opened."""
    proj = create_project(api_client, prefix="PT")
    issue = create_issue(api_client, proj["key"], "Time tab issue")
    activities = api_client.get("/api/v1/time-entries/activities/")
    assert activities.status_code == 200, activities.text
    resp = api_client.post(
        f"/api/v1/projects/{proj['key']}/time-entries/",
        json={
            "issue_id": issue["id"],
            "activity_id": activities.json()[0]["id"],
            "hours": 1.25,
            "spent_on": date.today().isoformat(),
            "comments": "Calibrated the widget",
        },
    )
    assert resp.status_code == 201, resp.text

    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/issue/{issue['key']}/")
    tab = admin_page.locator('.activity-tabs-header [data-tab="time"]')
    expect(tab.locator(".tab-count")).to_have_text("1")
    entries = admin_page.get_by_test_id("time-tab-entries")
    expect(entries.get_by_test_id("time-tab-table")).to_have_count(0)

    tab.click()
    expect(entries.get_by_test_id("time-tab-table")).to_be_visible()
    expect(entries).to_contain_text("Calibrated the widget")
    expect(entries).to_contain_text("1.25h")
    tracker.assert_no_errors()


def test_tab_query_parameter_opens_and_loads_the_tab(admin_page: Page, api_client: httpx.Client) -> None:
    """``?tab=attachments`` opens the tab on load and fetches its content straight away."""
    proj = create_project(api_client, prefix="PQ")
    issue = create_issue(api_client, proj["key"], "Deep link issue")
    admin_page.goto(f"/issue/{issue['key']}/?tab=attachments")
    panel = admin_page.locator("#issue-attachments-tab")
    expect(panel).to_be_visible()
    expect(panel).not_to_contain_text("Loading attachments")
    # Switching tabs puts the hash in the address and drops the query parameter.
    admin_page.locator('.activity-tabs-header [data-tab="activity"]').click()
    expect(panel).to_be_hidden()
    assert "tab=" not in admin_page.url
