"""E2E: the issue page's Attachments tab keeps its upload zone open.

- The zone is visible as soon as the tab opens, without an Upload button.
- Two files uploaded one after the other, with nothing clicked in between,
  both land in the list and the zone stays open.
- The zone opens the file picker from the keyboard (Enter and Space).
- A member who may only read the issue sees the list, not the zone.
- At 390 px the zone fits the screen and the page does not scroll sideways.
"""

from __future__ import annotations

import asyncio
import os
import re
from concurrent.futures import ThreadPoolExecutor

import asyncpg
import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]

USER_LOGIN = "e2e_user"


def _db_value(sql: str, *args: object) -> object:
    url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")

    async def _run() -> object:
        conn = await asyncpg.connect(url)
        try:
            return await conn.fetchval(sql, *args)
        finally:
            await conn.close()

    # pytest-playwright runs an event loop of its own; use a fresh one elsewhere.
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _run()).result()


def _pdf(name: str) -> dict:
    return {"name": name, "mimeType": "application/pdf", "buffer": b"%PDF-1.4\n% e2e\n"}


@pytest.fixture
def issue_ref(api_client: httpx.Client) -> str:
    project = create_project(api_client, prefix="AZ")
    return create_issue(api_client, project["key"], "Files for the release")["key"]


def _open_tab(page: Page, issue_ref: str):
    page.goto(f"/issue/{issue_ref}/?tab=attachments")
    panel = page.locator("#issue-attachments-tab")
    expect(panel).not_to_contain_text("Loading attachments")
    # The tab arrives as an HTML fragment; its Alpine component (and the zone's
    # click and key handlers) exist only once the count is rendered. A slow CI
    # runner can otherwise get a key press in before the handlers are bound.
    expect(panel.locator(".attachments-count")).to_have_text(re.compile(r"^\d+$"), timeout=15000)
    return panel


def test_the_zone_is_open_and_takes_two_uploads_in_a_row(admin_page: Page, issue_ref: str) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    panel = _open_tab(admin_page, issue_ref)

    zone = panel.get_by_test_id("attachments-upload-zone")
    expect(zone).to_be_visible()
    expect(panel.locator("button", has_text="Upload")).to_have_count(0)
    expect(panel.get_by_test_id("attachments-empty")).to_be_visible()

    file_input = panel.get_by_test_id("attachments-file-input")
    file_input.set_input_files([_pdf("first.pdf")])
    expect(panel.locator(".attachment-file", has_text="first.pdf")).to_be_visible()
    expect(zone).to_be_visible()
    file_input.set_input_files([_pdf("second.pdf")])
    expect(panel.locator(".attachment-file", has_text="second.pdf")).to_be_visible()

    expect(panel.locator(".attachment-file")).to_have_count(2)
    expect(panel.locator(".attachments-count")).to_have_text("2")
    expect(panel.get_by_test_id("attachments-empty")).to_have_count(0)
    expect(zone).to_be_visible()
    tracker.assert_no_errors()


def _arm_file_chooser(page: Page) -> None:
    """Make Playwright intercept file pickers from now on.

    Playwright switches interception on when the first ``filechooser`` listener is
    added, and sends that request without waiting for an answer. A key press sent
    right after ``expect_file_chooser()`` can reach the page first: the app opens
    the picker, nothing is intercepted, and the event never fires (about 1 run in
    15 on a quiet machine, most runs under CPU load). With a listener in place
    before the page is used, later ``expect_file_chooser()`` calls change nothing.
    """
    page.on("filechooser", lambda _chooser: None)


def test_enter_and_space_on_the_zone_open_the_file_picker(admin_page: Page, issue_ref: str) -> None:
    _arm_file_chooser(admin_page)
    panel = _open_tab(admin_page, issue_ref)
    zone = panel.get_by_test_id("attachments-upload-zone")
    zone.focus()
    with admin_page.expect_file_chooser() as chooser:
        admin_page.keyboard.press("Enter")
    chooser.value.set_files([_pdf("keyboard.pdf")])
    expect(panel.locator(".attachment-file", has_text="keyboard.pdf")).to_be_visible()

    zone.focus()
    with admin_page.expect_file_chooser() as chooser:
        admin_page.keyboard.press("Space")
    chooser.value.set_files([_pdf("space.pdf")])
    expect(panel.locator(".attachment-file", has_text="space.pdf")).to_be_visible()


def test_a_reader_who_may_not_add_files_sees_no_zone(auth_page: Page, api_client: httpx.Client, issue_ref: str) -> None:
    key = issue_ref.rsplit("-", 1)[0]
    issue_id = api_client.get(f"/api/v1/issues/{issue_ref}/").json()["id"]
    api_client.post(
        "/api/v1/attachments/",
        data={"container_type": "Issue", "container_id": str(issue_id)},
        files={"file": ("plan.pdf", b"%PDF-1.4\n", "application/pdf")},
    ).raise_for_status()
    role_id = _db_value(
        "INSERT INTO roles (name, permissions, issues_visibility) VALUES ($1, '[\"view_issues\"]'::jsonb, 'all') "
        "RETURNING id",
        f"Reader {key}",
    )
    user_id = _db_value("SELECT id FROM users WHERE lower(login) = $1", USER_LOGIN)
    resp = api_client.post(f"/api/v1/projects/{key}/members/", json={"user_id": user_id, "role_ids": [role_id]})
    assert resp.status_code in (200, 201), resp.text

    panel = _open_tab(auth_page, issue_ref)

    expect(panel.locator(".attachment-file", has_text="plan.pdf")).to_be_visible()
    expect(panel.get_by_test_id("attachments-upload-zone")).to_have_count(0)
    expect(panel.locator("button", has_text="Upload")).to_have_count(0)


def test_the_zone_fits_a_phone(admin_page: Page, issue_ref: str) -> None:
    admin_page.set_viewport_size({"width": 390, "height": 844})
    panel = _open_tab(admin_page, issue_ref)
    zone = panel.get_by_test_id("attachments-upload-zone")
    expect(zone).to_be_visible()

    box = zone.bounding_box()
    assert box is not None
    assert box["x"] >= 0 and box["x"] + box["width"] <= 390, box
    # Compact: well under the old block's height, so the list stays in view.
    assert box["height"] <= 110, box
    assert admin_page.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 0
    if os.environ.get("SP_SHOT"):
        admin_page.screenshot(path=f"{os.environ['SP_SHOT']}-attachments-390.png")
