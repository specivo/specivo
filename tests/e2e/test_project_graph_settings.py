"""E2E: the project settings General tab edits which metadata keys become link graph nodes."""

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]


def test_graph_metadata_keys_are_saved_from_the_general_tab(admin_page: Page, api_client: httpx.Client) -> None:
    key = create_project(api_client)["key"]
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{key}/settings/")
    field = admin_page.get_by_test_id("project-graph-metadata-keys")
    expect(field).to_have_value("component")
    expect(admin_page.get_by_label("Metadata keys in the link graph")).to_be_visible()

    field.fill("component, team ,  area")
    admin_page.get_by_test_id("project-general-save").click()
    expect(admin_page.get_by_test_id("project-general-message")).to_contain_text("Saved successfully.")
    assert api_client.get(f"/api/v1/projects/{key}/").json()["graph_metadata_keys"] == ["component", "team", "area"]

    admin_page.reload()
    expect(admin_page.get_by_test_id("project-graph-metadata-keys")).to_have_value("component, team, area")
    tracker.assert_no_errors()

    field = admin_page.get_by_test_id("project-graph-metadata-keys")
    field.fill("bad/key")
    admin_page.get_by_test_id("project-general-save").click()
    expect(admin_page.get_by_test_id("project-general-message")).to_contain_text("cannot contain '/'")


def test_people_edges_are_off_by_default_and_saved_from_the_general_tab(
    admin_page: Page, api_client: httpx.Client
) -> None:
    key = create_project(api_client)["key"]
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{key}/settings/")
    group = admin_page.get_by_test_id("project-people-edges")
    expect(group).to_be_visible()
    for box in ("Issue authors", "People who commented on an issue", "Wiki page editors"):
        expect(admin_page.get_by_label(box)).not_to_be_checked()

    admin_page.get_by_label("Issue authors").check()
    admin_page.get_by_label("People who commented on an issue").check()
    admin_page.get_by_test_id("project-general-save").click()
    expect(admin_page.get_by_test_id("project-general-message")).to_contain_text("Saved successfully.")
    assert api_client.get(f"/api/v1/projects/{key}/").json()["graph_people_edges"] == ["author", "commenter"]

    admin_page.reload()
    expect(admin_page.get_by_label("Issue authors")).to_be_checked()
    admin_page.get_by_label("Issue authors").uncheck()
    admin_page.get_by_test_id("project-general-save").click()
    expect(admin_page.get_by_test_id("project-general-message")).to_contain_text("Saved successfully.")
    assert api_client.get(f"/api/v1/projects/{key}/").json()["graph_people_edges"] == ["commenter"]
    tracker.assert_no_errors()
