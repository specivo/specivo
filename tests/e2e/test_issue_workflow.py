"""A tracker change refused by the workflow is explained on the issue form."""

import httpx
import pytest
from playwright.sync_api import Browser, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.pages.calendar_page import join_as_developer, role_id
from tests.e2e.test_calendar_consistency import _context, _make_user

pytestmark = pytest.mark.e2e


def test_the_edit_form_shows_the_destination_tracker_and_status(
    browser: Browser, e2e_server: str, api_client: httpx.Client
) -> None:
    project = create_project(api_client, prefix="WFE")["key"]
    issue = create_issue(api_client, project, "Check the proposed design")
    person = _make_user(api_client, e2e_server, "workflow_editor")
    join_as_developer(api_client, project, person.user_id)
    transitions_url = "/api/v1/admin/workflows/transitions/"
    transition = api_client.post(
        transitions_url,
        json={
            "tracker_id": issue["tracker"]["id"],
            "role_id": role_id(api_client, "Developer"),
            "old_status_id": issue["status"]["id"],
            "new_status_id": issue["status"]["id"],
        },
    )
    assert transition.status_code in (201, 409), transition.text

    context = _context(browser, person, e2e_server, "UTC")
    try:
        page = context.new_page()
        page.goto(f"/issue/{issue['key']}/edit/")
        tracker = page.get_by_label("Tracker", exact=True)
        other = tracker.locator(f"option:not([value='{issue['tracker']['id']}'])").first
        name = other.inner_text().strip()
        tracker.select_option(label=name)
        page.get_by_role("button", name="Save", exact=True).click()

        expect(page.get_by_role("alert").filter(has_text=name)).to_contain_text(issue["status"]["name"])
        stored = api_client.get(f"/api/v1/issues/{issue['key']}/")
        assert stored.json()["tracker"] == issue["tracker"]
    finally:
        context.close()
        person.api.close()
