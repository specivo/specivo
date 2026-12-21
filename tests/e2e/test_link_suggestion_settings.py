"""Save the link suggestion switches and keyword settings at desktop and mobile widths."""

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_project

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("width", (1440, 390))
def test_link_suggestion_settings_save(admin_page: Page, api_client: httpx.Client, width: int) -> None:
    admin_page.set_viewport_size({"width": width, "height": 900})
    admin_page.goto("/admin/settings/")
    form = admin_page.locator('form[action$="/admin/settings/cross-project-suggestions/"]')
    form.get_by_label("Allow link suggestions across projects").check()
    form.get_by_role("button", name="Save").click()
    expect(form.get_by_label("Allow link suggestions across projects")).to_be_checked()

    project = create_project(api_client, prefix="LSF")
    admin_page.goto(f"/projects/{project['key']}/settings/")
    method = admin_page.get_by_label("Link suggestion method")
    expect(method).to_have_css("appearance", "none")
    method.select_option("keyword")
    admin_page.get_by_label("Keyword similarity threshold").fill("0.4")
    admin_page.get_by_label("Suggest links to other projects").check()
    admin_page.get_by_test_id("project-general-save").click()
    expect(admin_page.get_by_test_id("project-general-message")).to_be_visible()

    response = api_client.get(f"/api/v1/projects/{project['key']}/")
    assert response.status_code == 200
    settings = response.json()
    assert settings["similar_links_method"] == "keyword"
    assert settings["similar_links_keyword_threshold"] == 0.4
    assert settings["similar_links_cross_project"] is True
