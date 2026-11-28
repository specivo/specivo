"""E2E tests for the issues list page (/projects/{key}/issues/).

Covers list rendering, board view toggle, kanban lanes, progress bar,
and issue visibility after API creation.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project, unique_key
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.issue_list_page import IssueListPage

pytestmark = [pytest.mark.e2e]


# ---------------------------------------------------------------------------
# Module-scoped fixture — shared project with issues
# ---------------------------------------------------------------------------


@pytest.fixture
def project_with_issues(api_client: httpx.Client) -> str:
    """Create a project with two issues, return the project key."""
    proj = create_project(api_client, prefix="PI")
    create_issue(api_client, proj["key"], "Test issue for board")
    create_issue(api_client, proj["key"], "Second test issue")
    return proj["key"]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_no_console_errors(admin_page: Page, project_with_issues: str) -> None:
    """Loading the issues page produces no JS console errors."""
    tracker = ConsoleErrorTracker().attach(admin_page)
    admin_page.goto(f"/projects/{project_with_issues}/issues/")
    admin_page.wait_for_load_state("networkidle")
    tracker.assert_no_errors()


def test_issues_list_renders(admin_page: Page, project_with_issues: str) -> None:
    """Issues page shows h1 'Issues' and the New Issue button."""
    issues = IssueListPage(admin_page)
    issues.navigate(project_with_issues)
    issues.expect_loaded()
    expect(issues.new_issue_button).to_be_visible()


@pytest.mark.usefixtures("forget_issue_list_view")
def test_board_view_toggle(admin_page: Page, project_with_issues: str) -> None:
    """Clicking the board view toggle switches to the kanban board."""
    admin_page.goto(f"/projects/{project_with_issues}/issues/")
    admin_page.wait_for_load_state("networkidle")
    toggle = admin_page.locator(".view-toggle-btn", has_text="Board")
    expect(toggle).to_be_visible()
    toggle.click()
    admin_page.wait_for_load_state("networkidle")
    expect(admin_page.locator(".kanban-column").first).to_be_visible(timeout=5000)


def test_board_lanes_visible(admin_page: Page, project_with_issues: str) -> None:
    """Board view shows kanban columns."""
    admin_page.goto(f"/projects/{project_with_issues}/issues/?view=board")
    admin_page.wait_for_load_state("networkidle")
    cols = admin_page.locator(".kanban-column")
    expect(cols.first).to_be_visible(timeout=5000)
    assert cols.count() >= 1, "Expected at least one kanban column"


def test_board_progress_bar(admin_page: Page, project_with_issues: str) -> None:
    """Board view includes a progress bar element."""
    admin_page.goto(f"/projects/{project_with_issues}/issues/?view=board")
    admin_page.wait_for_load_state("networkidle")
    expect(admin_page.locator(".board-progress").first).to_be_visible(timeout=5000)


def test_created_issue_appears(admin_page: Page, api_client: httpx.Client, project_with_issues: str) -> None:
    """An issue created via API appears in the list after reload."""
    subject = f"Dynamic issue {unique_key()}"
    create_issue(api_client, project_with_issues, subject)

    issues = IssueListPage(admin_page)
    issues.navigate(project_with_issues)
    issues.expect_issue_visible(subject)


def test_page_size_select_navigates_on_this_site(admin_page: Page, project_with_issues: str) -> None:
    """Changing the page size reloads the same list with ``per_page`` set and no ``page``.

    The list's links name the view on screen, so a saved Board choice does not
    turn the next page into the board.
    """
    admin_page.goto(f"/projects/{project_with_issues}/issues/?page=1&per_page=10")
    admin_page.wait_for_load_state("networkidle")
    with admin_page.expect_navigation():
        admin_page.locator("select[data-pagination-per-page]").select_option("50")
    url = urlsplit(admin_page.url)
    assert url.path.rstrip("/") == f"/projects/{project_with_issues}/issues"
    assert parse_qs(url.query) == {"view": ["list"], "per_page": ["50"]}


def test_paging_through_the_list_keeps_the_filters(admin_page: Page, api_client: httpx.Client) -> None:
    """Next and page-number links carry ``page``, the filters and the page size; never an offset."""
    key = create_project(api_client, prefix="PG")["key"]
    for n in range(12):
        create_issue(api_client, key, f"Paged issue {n:02d}")

    admin_page.goto(f"/projects/{key}/issues/?status=all&sort=subject:asc&per_page=5")
    admin_page.wait_for_load_state("networkidle")
    pager = admin_page.locator("nav.sp-pagination")
    expect(pager).to_contain_text("1–5 of 12")
    expect(pager).to_contain_text("Page 1 of 3")

    with admin_page.expect_navigation():
        pager.locator("a[rel=next]").click()
    query = parse_qs(urlsplit(admin_page.url).query)
    assert query == {"status": ["all"], "sort": ["subject:asc"], "view": ["list"], "page": ["2"], "per_page": ["5"]}
    expect(admin_page.locator("nav.sp-pagination")).to_contain_text("6–10 of 12")
    expect(admin_page.locator(".issue-table")).to_contain_text("Paged issue 05")

    with admin_page.expect_navigation():
        admin_page.locator("nav.sp-pagination .sp-pagination-pages a", has_text="3").click()
    assert parse_qs(urlsplit(admin_page.url).query)["page"] == ["3"]
    expect(admin_page.locator("nav.sp-pagination")).to_contain_text("11–12 of 12")
    hrefs = admin_page.locator("nav.sp-pagination a.sp-page-link").evaluate_all("els => els.map(e => e.href)")
    assert hrefs and not any("offset=" in h or "limit=" in h for h in hrefs)

    # A page past the end says so and links back to the last page.
    admin_page.goto(f"/projects/{key}/issues/?status=all&per_page=5&page=9")
    past = admin_page.locator('[data-testid="pagination-past-end"]')
    expect(past).to_be_visible()
    with admin_page.expect_navigation():
        past.locator("a").click()
    assert parse_qs(urlsplit(admin_page.url).query)["page"] == ["3"]


def test_board_per_column_select_keeps_the_other_parameters(admin_page: Page, project_with_issues: str) -> None:
    """The board's cards-per-column select replaces only ``board_per_col``."""
    admin_page.goto(f"/projects/{project_with_issues}/issues/?view=board&board_per_col=10")
    admin_page.wait_for_load_state("networkidle")
    with admin_page.expect_navigation():
        admin_page.locator("select[data-board-per-col]").select_option("25")
    query = parse_qs(urlsplit(admin_page.url).query)
    assert query == {"view": ["board"], "board_per_col": ["25"]}


def test_a_lane_pages_in_place_without_changing_the_url(admin_page: Page, api_client: httpx.Client) -> None:
    """Paging one lane swaps that lane only: same URL, no navigation, the other lanes unchanged."""
    key = create_project(api_client, prefix="LN")["key"]
    for n in range(23):
        create_issue(api_client, key, f"Lane card {n:02d}")
    started = create_issue(api_client, key, "Other lane card")
    new_id = started["status"]["id"]
    allowed = api_client.get(f"/api/v1/issues/{started['key']}/allowed-statuses/").json()["allowed_status_ids"]
    other_id = next(sid for sid in allowed if sid != new_id)
    resp = api_client.patch(
        f"/api/v1/issues/{started['key']}/", json={"status_id": other_id, "lock_version": started["lock_version"]}
    )
    assert resp.status_code == 200, resp.text
    other = {"id": other_id}

    url = f"/projects/{key}/issues/?view=board&status=all&board_per_col=10"
    admin_page.goto(url)
    admin_page.wait_for_load_state("networkidle")
    admin_page.evaluate("window.__laneMarker = 'kept'")
    before = admin_page.url
    lane = admin_page.locator(f'.kanban-column[data-status-id="{new_id}"]')
    other_lane = admin_page.locator(f'.kanban-column[data-status-id="{other["id"]}"]')
    other_html = other_lane.inner_html()
    expect(lane.locator(".kanban-footer-info")).to_have_text("1–10 of 23")

    lane.locator('[data-lane-nav="next"]').focus()
    admin_page.keyboard.press("Enter")
    expect(lane.locator(".kanban-footer-info")).to_have_text("11–20 of 23")
    lane.locator('[data-lane-nav="next"]').click()
    expect(lane.locator(".kanban-footer-info")).to_have_text("21–23 of 23")
    expect(lane.locator(".kanban-card")).to_have_count(3)
    expect(admin_page.locator("[data-lane-announce]")).to_have_text("Showing 21–23 of 23")
    # The focus stays on the lane's pager after the swap.
    assert admin_page.evaluate("document.activeElement.getAttribute('data-lane-nav')") in ("prev", "first")

    assert admin_page.url == before
    assert admin_page.evaluate("window.__laneMarker") == "kept"
    assert other_lane.inner_html() == other_html

    # A live refresh of the board keeps the lane on its page.
    admin_page.mouse.move(0, 0)
    admin_page.evaluate("document.activeElement && document.activeElement.blur()")
    expect(admin_page.locator("html")).to_have_attribute("data-sp-realtime", "online", timeout=15000)
    current = api_client.get(f"/api/v1/issues/{started['key']}/").json()
    resp = api_client.patch(
        f"/api/v1/issues/{started['key']}/", json={"subject": "Renamed card", "lock_version": current["lock_version"]}
    )
    assert resp.status_code == 200, resp.text
    expect(other_lane.locator(".kanban-card-title")).to_have_text("Renamed card", timeout=10000)
    expect(lane.locator(".kanban-footer-info")).to_have_text("21–23 of 23")
    # The lane pagers still page in place after that refresh.
    lane.locator('[data-lane-nav="prev"]').click()
    expect(lane.locator(".kanban-footer-info")).to_have_text("11–20 of 23")
    assert admin_page.url == before
    assert admin_page.evaluate("window.__laneMarker") == "kept"
