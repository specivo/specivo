"""E2E tests for issue list, create, and detail pages."""

import re

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project, unique_key
from tests.e2e.pages.issue_form_page import IssueFormPage
from tests.e2e.pages.issue_list_page import IssueListPage

pytestmark = [pytest.mark.e2e]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _create_project(api: httpx.Client) -> dict:
    """Create a project via API and return the response dict."""
    return create_project(api)


_create_issue = create_issue


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_issue_list_renders(admin_page: Page, api_client: httpx.Client) -> None:
    """Issue list page loads and shows the 'New Issue' button."""
    project = _create_project(api_client)
    issues = IssueListPage(admin_page)
    issues.navigate(project["key"])
    issues.expect_loaded()
    expect(issues.new_issue_button).to_be_visible()


def test_issue_list_shows_created_issue(admin_page: Page, api_client: httpx.Client) -> None:
    """An issue created via API appears in the issue list."""
    project = _create_project(api_client)
    subject = f"E2E Issue {unique_key()}"
    _create_issue(api_client, project["key"], subject)

    issues = IssueListPage(admin_page)
    issues.navigate(project["key"])
    issues.expect_issue_visible(subject)


def test_issue_list_empty_state(admin_page: Page, api_client: httpx.Client) -> None:
    """Empty project shows 'No issues found' state."""
    project = _create_project(api_client)
    issues = IssueListPage(admin_page)
    issues.navigate(project["key"])
    expect(issues.empty_state).to_be_visible()


def test_create_issue_via_form(admin_page: Page, api_client: httpx.Client) -> None:
    """Create an issue through the Alpine.js form and verify redirect."""
    project = _create_project(api_client)
    subject = f"E2E Created {unique_key()}"

    form = IssueFormPage(admin_page)
    form.navigate_new(project["key"])
    form.expect_loaded()
    form.fill_subject(subject)
    form.fill_description("Created by E2E test")
    # Wait for Alpine.js to enable the submit button
    expect(form.submit_button).to_be_enabled(timeout=3000)
    form.submit()

    # Lands on the new issue's own page (not a 404 that merely echoes the URL).
    admin_page.wait_for_url(re.compile(rf"/issue/{project['key']}-\d+/$"), timeout=10000)
    expect(admin_page.locator("h1.issue-title", has_text=subject).first).to_be_visible()


def test_reparent_from_the_issue_form_records_history(admin_page: Page, api_client: httpx.Client) -> None:
    project = _create_project(api_client)
    first = _create_issue(api_client, project["key"], "Initial parent")
    second = _create_issue(api_client, project["key"], "Replacement parent")
    child = _create_issue(api_client, project["key"], "Child issue", parent_id=first["id"])

    admin_page.goto(f"/issue/{child['key']}/edit/")
    parent_input = admin_page.get_by_role("combobox", name="Parent issue (optional)")
    expect(parent_input).to_have_value(first["key"])
    parent_input.fill(second["subject"])
    admin_page.get_by_role("option", name=re.compile(re.escape(second["key"]))).click()
    admin_page.get_by_role("button", name="Save", exact=True).click()

    admin_page.wait_for_url(f"**/issue/{child['key']}/")
    history = admin_page.locator(".journal-entry").filter(has_text="Parent changed from")
    expect(history.locator(".sp-change-old")).to_have_text(first["key"])
    expect(history.locator(".sp-change-new")).to_have_text(second["key"])


@pytest.mark.parametrize("lookup_fails", [False, True])
def test_parent_lookup_requires_a_key_and_reports_network_failure(
    admin_page: Page, api_client: httpx.Client, lookup_fails: bool
) -> None:
    project = _create_project(api_client)
    parent = _create_issue(api_client, project["key"], "Possible parent")
    child = _create_issue(api_client, project["key"], "Child issue")
    admin_page.goto(f"/issue/{child['key']}/edit/")
    parent_input = admin_page.get_by_role("combobox", name="Parent issue (optional)")

    if lookup_fails:
        admin_page.route(f"**/api/v1/issues/{parent['key']}/", lambda route: route.abort())
        parent_input.fill(parent["key"])
        error = "Could not look up the parent issue. Try again."
    else:
        parent_input.fill(str(parent["id"]))
        error = "Choose an issue from this project as the parent."
    admin_page.get_by_role("button", name="Save", exact=True).click()
    expect(admin_page.get_by_text(error)).to_be_visible()


def test_new_issue_form_renders(admin_page: Page, api_client: httpx.Client) -> None:
    """New issue form loads with Alpine.js issueForm component."""
    project = _create_project(api_client)
    form = IssueFormPage(admin_page)
    form.navigate_new(project["key"])
    form.expect_loaded()
    expect(admin_page.locator(".form-card")).to_be_visible()


def test_issue_detail_page(admin_page: Page, api_client: httpx.Client) -> None:
    """Issue detail page shows issue subject and metadata."""
    project = _create_project(api_client)
    subject = f"E2E Detail {unique_key()}"
    issue = _create_issue(api_client, project["key"], subject)

    admin_page.goto(f"/issue/{issue['key']}/")
    expect(admin_page.locator(f"text={subject}")).to_be_visible()


def test_issue_list_filter_by_status(admin_page: Page, api_client: httpx.Client) -> None:
    """Filtering issues by status 'closed' shows no results when all are open."""
    project = _create_project(api_client)
    _create_issue(api_client, project["key"], f"Open Issue {unique_key()}")

    issues = IssueListPage(admin_page)
    issues.navigate(project["key"])
    issues.filter_by_status("closed")
    # After filtering by closed, the issue table should be empty or show empty state
    expect(admin_page.locator(".issue-table tbody tr")).to_have_count(0, timeout=5000)
