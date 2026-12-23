"""E2E: the meeting form's Version and Sprint pickers, from the keyboard, and the end date.

The fields search as the user types (filterCombobox kind ``choice``): Down
moves through the suggestions, Enter picks one, which shows as a chip with a
clear button; a closed version is not offered. A meeting that ends the next
day is saved with its end date and comes back with it.
"""

from __future__ import annotations

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.meeting_page import MeetingForm, MeetingPage

pytestmark = [pytest.mark.e2e]


@pytest.fixture
def project(api_client: httpx.Client) -> str:
    key = create_project(api_client, "MFP")["key"]
    for name, status in (("Orchid 1.0", "open"), ("Orchid 0.9", "closed")):
        version = api_client.post(f"/api/v1/projects/{key}/versions/", json={"name": name})
        assert version.status_code == 201, version.text
        if status != "open":
            done = api_client.patch(f"/api/v1/projects/{key}/versions/{version.json()['id']}/", json={"status": status})
            assert done.status_code == 200, done.text
    sprint = api_client.post(f"/api/v1/projects/{key}/sprints/", json={"name": "Lotus sprint"})
    assert sprint.status_code == 201, sprint.text
    return key


def test_pick_a_version_and_a_sprint_from_the_keyboard(
    admin_page: Page, api_client: httpx.Client, project: str
) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{project}/meetings/new/")
    form = MeetingForm(admin_page)
    form.wait_ready()
    form.title.fill("Two-day planning workshop")
    form.date.fill("2026-12-10")
    form.start.fill("10:00")
    form.end.fill("16:00")
    form.end_date.fill("2026-12-11")
    form.timezone.fill("Asia/Bangkok")

    form.version_search.focus()
    form.version_search.press_sequentially("Orchid")
    menu = admin_page.locator("#sp-pick-sp-mf-version-list")
    expect(menu.get_by_role("option")).to_have_count(1)
    expect(menu.get_by_role("option")).to_contain_text("Orchid 1.0")
    form.version_search.press("ArrowDown")
    form.version_search.press("Enter")
    expect(form.version_chosen).to_contain_text("Orchid 1.0")
    expect(admin_page.locator("#sp-mf-version-current")).to_have_text("Chosen: Orchid 1.0")
    expect(form.version_search).to_have_value("")
    expect(form.version_search).to_be_focused()

    form.sprint_search.focus()
    expect(admin_page.locator("#sp-pick-sp-mf-sprint-list").get_by_role("option")).to_contain_text("Lotus sprint")
    form.sprint_search.press("Enter")
    expect(form.sprint_chosen).to_contain_text("Lotus sprint")

    # Clearing from the keyboard keeps the focus in the field.
    form.sprint_clear.focus()
    form.sprint_clear.press("Enter")
    expect(form.sprint_chosen).to_be_hidden()
    expect(form.sprint_search).to_be_focused()
    # The focus came back quietly: the list stays closed, so Enter does not pick on its own.
    sprints = admin_page.locator("#sp-pick-sp-mf-sprint-list")
    expect(sprints).to_be_hidden()
    expect(form.sprint_search).to_have_attribute("aria-describedby", "sp-mf-sprint-current")
    expect(admin_page.locator("#sp-mf-sprint-current")).to_have_text("Nothing chosen")
    form.sprint_search.press("ArrowDown")
    expect(sprints.get_by_role("option").first).to_be_visible()
    form.sprint_search.press("Enter")
    expect(form.sprint_chosen).to_contain_text("Lotus sprint")

    form.save.click()
    page = MeetingPage(admin_page)
    expect(page.header).to_contain_text("Two-day planning workshop")
    expect(page.details).to_contain_text("Orchid 1.0")
    expect(page.details).to_contain_text("Lotus sprint")

    number = int(admin_page.url.rstrip("/").split("/meetings/")[1].split("/")[0])
    stored = api_client.get(f"/api/v1/projects/{project}/meetings/{number}/").json()
    assert stored["ends_at"].startswith("2026-12-11T09:00"), stored  # 16:00 in Bangkok
    admin_page.goto(f"/projects/{project}/meetings/{number}/edit/")
    form.wait_ready()
    expect(form.end_date).to_have_value("2026-12-11")
    expect(form.version_chosen).to_contain_text("Orchid 1.0")
    tracker.assert_no_errors()
