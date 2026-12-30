"""E2E tests for the search page — layout, mode buttons, scope tabs."""

from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import (
    ConsoleErrorTracker,
    assert_header_search,
)

pytestmark = [pytest.mark.e2e]


def test_no_console_errors(admin_page: Page) -> None:
    """Search page loads without JS console errors."""
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto("/search/")
    admin_page.wait_for_load_state("networkidle")
    tracker.assert_no_errors()


def test_search_page_renders(admin_page: Page) -> None:
    """Search page shows the search input."""
    admin_page.goto("/search/")
    admin_page.wait_for_load_state("networkidle")
    expect(admin_page.locator("main input[name='q']")).to_be_visible()


def test_mode_buttons_visible(admin_page: Page) -> None:
    """Hybrid and Keyword mode buttons are visible."""
    admin_page.goto("/search/")
    admin_page.wait_for_load_state("networkidle")
    expect(admin_page.locator(".mode-toggle-btn:has-text('Hybrid')")).to_be_visible()
    expect(admin_page.locator(".mode-toggle-btn:has-text('Keyword')")).to_be_visible()


def test_scope_tabs_visible(admin_page: Page) -> None:
    """All, Issues, Wiki scope tabs are visible."""
    admin_page.goto("/search/")
    admin_page.wait_for_load_state("networkidle")
    expect(admin_page.locator(".scope-tab:has-text('All')")).to_be_visible()
    expect(admin_page.locator(".scope-tab:has-text('Issues')")).to_be_visible()
    expect(admin_page.locator(".scope-tab:has-text('Wiki')")).to_be_visible()


def test_header_search(admin_page: Page) -> None:
    """Global search field is visible in the header."""
    admin_page.goto("/search/")
    assert_header_search(admin_page)


@pytest.fixture
def search_projects(api_client):
    projects = [create_project(api_client, prefix="SPF") for _ in range(3)]
    issues = [create_issue(api_client, project["key"], "Tourmaline checklist") for project in projects]
    return projects, issues


def test_project_filters_use_htmx_and_keep_the_search_in_the_url(admin_page, api_client, search_projects):
    projects, issues = search_projects
    first, second, _third = [project["key"] for project in projects]
    tagged = api_client.post(f"/api/v1/issues/{issues[0]['key']}/tags/", json={"name": "tourmaline"})
    assert tagged.status_code == 201, tagged.text
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.set_viewport_size({"width": 1440, "height": 900})
    admin_page.goto(f"/projects/{first}/issues/")
    header_search = admin_page.locator("#global-search")
    header_search.fill("tourmaline")
    header_search.press("Enter")

    chips = admin_page.locator('[data-filter-chip="project_keys"]')
    results = admin_page.locator(".search-results")
    expect(chips).to_have_count(1)
    expect(chips).to_contain_text(first)
    expect(results).to_contain_text(issues[0]["key"])
    expect(results).not_to_contain_text(issues[1]["key"])

    picker = admin_page.get_by_role("combobox", name="Filter by projects")
    picker.fill(second)
    option = admin_page.get_by_role("option").filter(has_text=second)
    expect(option).to_be_visible()
    with admin_page.expect_response(lambda response: response.request.headers.get("hx-request") == "true"):
        option.click()
    expect(chips).to_have_count(2)
    expect(results).to_contain_text(issues[1]["key"])
    expect(results).not_to_contain_text(issues[2]["key"])
    assert parse_qs(urlsplit(admin_page.url).query)["project_keys"] == [first, second]

    current = urlsplit(admin_page.url)
    params = parse_qs(current.query)
    params["scope"] = ["comments"]
    admin_page.goto(current._replace(query=urlencode(params, doseq=True)).geturl())
    expect(admin_page.locator('.scope-tab[data-value="comments"]')).to_have_attribute("aria-pressed", "true")
    admin_page.get_by_label("Filter by tags").fill("tourmaline")
    admin_page.locator(".sp-tag-field .sp-ac-row").get_by_text("tourmaline", exact=True).click()
    expect(chips).to_have_count(2)
    expect(results).not_to_contain_text(issues[1]["key"])
    params = parse_qs(urlsplit(admin_page.url).query)
    assert params["tag"] == ["tourmaline"]
    assert params["scope"] == ["all"]
    expect(results).to_contain_text(issues[0]["key"])

    admin_page.reload()
    expect(chips).to_have_count(2)
    admin_page.locator(".sp-tag-field .sp-meta-tag-remove").click()
    expect(results).to_contain_text(issues[1]["key"])
    chips.filter(has_text=first).get_by_role("link").click()
    expect(chips).to_have_count(1)
    expect(results).not_to_contain_text(issues[0]["key"])
    chips.filter(has_text=second).get_by_role("link").click()
    expect(chips).to_have_count(0)
    expect(results).to_contain_text(issues[2]["key"])
    assert "project_keys" not in parse_qs(urlsplit(admin_page.url).query)
    tracker.assert_no_errors()


def test_project_filters_fit_at_phone_width(admin_page, search_projects):
    projects, _issues = search_projects
    admin_page.set_viewport_size({"width": 390, "height": 844})
    qs = urlencode([("project_keys", project["key"]) for project in projects])
    admin_page.goto(f"/search/?{qs}")

    picker = admin_page.get_by_role("combobox", name="Filter by projects")
    tags = admin_page.get_by_label("Filter by tags")
    expect(picker).to_be_visible()
    expect(tags).to_be_visible()
    picker_bounds, tag_bounds = picker.bounding_box(), tags.bounding_box()
    assert picker_bounds is not None and tag_bounds is not None
    assert picker_bounds["x"] + picker_bounds["width"] <= 390
    assert tag_bounds["x"] + tag_bounds["width"] <= 390
    assert tag_bounds["y"] > picker_bounds["y"]
    chips = admin_page.locator('[data-filter-chip="project_keys"]')
    expect(chips).to_have_count(3)
    expect(chips.first.locator(".sp-filter-chip-label")).to_have_text(
        f"Project: {projects[0]['name']} ({projects[0]['key']})"
    )


@pytest.mark.parametrize("width", [1280, 390])
def test_the_project_filter_fills_its_column(admin_page: Page, width: int) -> None:
    admin_page.set_viewport_size({"width": width, "height": 844})
    admin_page.goto("/search/")
    picker = admin_page.get_by_role("combobox", name="Filter by projects")
    column = admin_page.locator(".sp-search-filters > .sp-form-field").first
    expect(picker).to_be_visible()
    picker_bounds, column_bounds = picker.bounding_box(), column.bounding_box()
    assert picker_bounds is not None and column_bounds is not None
    assert picker_bounds["width"] == pytest.approx(column_bounds["width"], abs=1)
