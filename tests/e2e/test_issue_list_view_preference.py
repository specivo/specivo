"""E2E: the issue list opens in the view the reader last chose.

- Board is clicked; after another page, the sidebar's Issues link opens the
  board again, and the address carries a single ``view``.
- A link with ``?view=list`` shows the list without changing the saved choice.
- List switches back, and the sidebar link then opens the list.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project

pytestmark = [pytest.mark.e2e, pytest.mark.usefixtures("forget_issue_list_view")]


def _view_params(page: Page) -> list[str]:
    return parse_qs(urlsplit(page.url).query).get("view", [])


def _sidebar_issues(page: Page, key: str):
    return page.locator(f".sidebar-item[href$='/projects/{key}/issues/']")


def test_the_choice_follows_the_reader_back_through_the_sidebar(admin_page: Page, api_client: httpx.Client) -> None:
    project = create_project(api_client, prefix="VP")
    create_issue(api_client, project["key"], "A card on the board")
    key = project["key"]

    admin_page.goto(f"/projects/{key}/issues/?status=all")
    expect(admin_page.locator(".view-toggle-btn.active")).to_have_text("List")
    with admin_page.expect_navigation():
        admin_page.locator(".view-toggle-btn", has_text="Board").click()
    expect(admin_page.locator(".kanban-column").first).to_be_visible()
    assert _view_params(admin_page) == ["board"]
    assert parse_qs(urlsplit(admin_page.url).query).get("status") == ["all"]
    assert "view_set" not in admin_page.url

    admin_page.goto(f"/projects/{key}/")
    with admin_page.expect_navigation():
        _sidebar_issues(admin_page, key).click()
    expect(admin_page.locator(".view-toggle-btn.active")).to_have_text("Board")
    expect(admin_page.locator(".kanban-column").first).to_be_visible()

    # A shared List link shows the list and leaves the saved Board alone.
    admin_page.goto(f"/projects/{key}/issues/?view=list")
    expect(admin_page.locator(".view-toggle-btn.active")).to_have_text("List")
    admin_page.goto(f"/projects/{key}/issues/")
    expect(admin_page.locator(".view-toggle-btn.active")).to_have_text("Board")

    # Apply keeps the view on screen, with one view parameter.
    with admin_page.expect_navigation():
        admin_page.locator(".filter-bar button[type=submit]", has_text="Apply").click()
    assert _view_params(admin_page) == ["board"]

    with admin_page.expect_navigation():
        admin_page.locator(".view-toggle-btn", has_text="List").click()
    assert _view_params(admin_page) == ["list"]
    admin_page.goto(f"/projects/{key}/")
    with admin_page.expect_navigation():
        _sidebar_issues(admin_page, key).click()
    expect(admin_page.locator(".view-toggle-btn.active")).to_have_text("List")
