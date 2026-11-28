"""Live boards against a real server, with two users.

The admin (``api_client``) changes issues through the API; ``e2e_user``
watches the board in the browser (``auth_page``):

- a status change moves the card to its new lane on the project board, with
  the highlight and the "moved by" chip, and the board's horizontal scroll
  position and the focus stay where they were;
- on the sprint board an issue that enters the sprint appears and one that
  leaves it disappears;
- while the pointer rests on the board nothing moves: the pill appears and
  the change applies on click;
- with the WebSocket route blocked the board renders as before, with no error;
- the board and the pill fit a 390 px wide viewport.
"""

from __future__ import annotations

import asyncio
import os
import re
from concurrent.futures import ThreadPoolExecutor

import asyncpg
import httpx
import pytest
from playwright.sync_api import Locator, Page, WebSocketRoute, expect

from specivo.testing.e2e_base import create_issue, create_project

pytestmark = [pytest.mark.e2e]

USER_LOGIN = "e2e_user"
_CHANGED = re.compile(r"\bsp-live-changed\b")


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


def _status_id(name: str) -> int:
    value = _db_value("SELECT id FROM issue_statuses WHERE name = $1", name)
    assert value is not None, name
    return int(value)  # type: ignore[call-overload]


@pytest.fixture
def board_project(api_client: httpx.Client) -> dict:
    """A project the watching user is a member of (sees every issue)."""
    project = create_project(api_client, prefix="LIVE")
    role_id = _db_value(
        "INSERT INTO roles (name, permissions, issues_visibility) VALUES ($1, '[\"view_issues\"]'::jsonb, 'all') "
        "RETURNING id",
        f"Live {project['key']}",
    )
    user_id = _db_value("SELECT id FROM users WHERE lower(login) = $1", USER_LOGIN)
    resp = api_client.post(
        f"/api/v1/projects/{project['key']}/members/", json={"user_id": user_id, "role_ids": [role_id]}
    )
    assert resp.status_code in (200, 201), resp.text
    return project


def _patch(api: httpx.Client, key: str, **fields: object) -> dict:
    current = api.get(f"/api/v1/issues/{key}/")
    assert current.status_code == 200, current.text
    resp = api.patch(f"/api/v1/issues/{key}/", json={**fields, "lock_version": current.json()["lock_version"]})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _column(page: Page, status_id: int) -> Locator:
    return page.locator(f".kanban-column[data-status-id='{status_id}']")


def _card(page: Page, issue: dict) -> Locator:
    return page.locator(f".kanban-card[data-issue-id='{issue['id']}']")


def _expect_online(page: Page) -> None:
    expect(page.locator("html")).to_have_attribute("data-sp-realtime", "online", timeout=15000)


def _park_pointer(page: Page) -> None:
    """Move the pointer onto the page header, outside the board."""
    page.mouse.move(5, 5)


def test_a_status_change_moves_the_card_on_the_project_board(
    auth_page: Page, api_client: httpx.Client, board_project: dict
) -> None:
    page = auth_page
    page.set_viewport_size({"width": 700, "height": 900})
    issue = create_issue(api_client, board_project["key"], "Card that moves")
    create_issue(api_client, board_project["key"], "Card that stays")
    new_id, doing_id = _status_id("New"), _status_id("In Progress")

    page.goto(f"/projects/{board_project['key']}/issues/?view=board")
    _expect_online(page)
    expect(_column(page, new_id).locator(".kanban-card")).to_have_count(2)
    _park_pointer(page)

    # A horizontal scroll position and focus outside the board, which the refresh must keep.
    page.locator(".kanban-board").evaluate("el => { el.style.scrollBehavior = 'auto'; el.scrollLeft = 120; }")
    left = page.locator(".kanban-board").evaluate("el => el.scrollLeft")
    assert left > 0
    page.locator(".filter-bar select[name='status']").focus()

    _patch(api_client, issue["key"], status_id=doing_id)

    moved = _column(page, doing_id).locator(f".kanban-card[data-issue-id='{issue['id']}']")
    expect(moved).to_be_visible(timeout=5000)
    expect(moved).to_have_class(_CHANGED)
    expect(moved.locator(".sp-live-chip")).to_have_text("E2E Admin moved this to In Progress")
    expect(_column(page, new_id).locator(".kanban-card")).to_have_count(1)
    expect(_column(page, doing_id).locator(".kanban-count")).to_have_text("1")
    expect(page.locator(".board-progress-stats")).to_contain_text("In Progress 1")
    assert page.locator(".kanban-board").evaluate("el => el.scrollLeft") == left
    expect(page.locator(".filter-bar select[name='status']")).to_be_focused()
    expect(page.locator(".sp-live-board [aria-live='polite']:not([data-lane-announce])")).to_have_text(
        f"{issue['key']} moved to In Progress by E2E Admin.", timeout=3000
    )
    # The ring fades: the class goes after four seconds; the chip stays until the next refresh.
    expect(moved).not_to_have_class(_CHANGED, timeout=8000)
    expect(moved.locator(".sp-live-chip")).to_be_visible()


def test_issues_enter_and_leave_the_sprint_board(
    auth_page: Page, api_client: httpx.Client, board_project: dict
) -> None:
    page = auth_page
    key = board_project["key"]
    resp = api_client.post(f"/api/v1/projects/{key}/sprints/", json={"name": "Live sprint"})
    assert resp.status_code == 201, resp.text
    sprint = resp.json()
    staying = create_issue(api_client, key, "Already planned")
    _patch(api_client, staying["key"], sprint_id=sprint["id"])
    joining = create_issue(api_client, key, "Joins the sprint")

    page.goto(f"/projects/{key}/sprints/{sprint['id']}/board/")
    _expect_online(page)
    _park_pointer(page)
    expect(page.locator(".kanban-card")).to_have_count(1)

    _patch(api_client, joining["key"], sprint_id=sprint["id"])
    expect(_card(page, joining)).to_be_visible(timeout=5000)
    expect(_card(page, joining)).to_have_class(_CHANGED)
    expect(_card(page, joining).locator(".sp-live-chip")).to_contain_text("E2E Admin")

    _patch(api_client, staying["key"], sprint_id=None)
    expect(_card(page, staying)).to_have_count(0, timeout=5000)
    expect(page.locator(".kanban-card")).to_have_count(1)


def test_while_the_pointer_rests_on_the_board_the_change_waits_behind_the_pill(
    auth_page: Page, api_client: httpx.Client, board_project: dict
) -> None:
    page = auth_page
    issue = create_issue(api_client, board_project["key"], "Card under the pointer")
    new_id, doing_id = _status_id("New"), _status_id("In Progress")
    page.goto(f"/projects/{board_project['key']}/issues/?view=board")
    _expect_online(page)
    _card(page, issue).hover()

    _patch(api_client, issue["key"], status_id=doing_id)

    pill = page.locator(".sp-live-pill")
    expect(pill).to_be_visible(timeout=5000)
    expect(pill).to_have_text("Board updated, 1 change. Refresh")
    # Nothing moved while the pointer stays, even after the idle delay.
    page.wait_for_timeout(2500)
    expect(_column(page, new_id).locator(f".kanban-card[data-issue-id='{issue['id']}']")).to_be_visible()

    pill.click()
    expect(_column(page, doing_id).locator(f".kanban-card[data-issue-id='{issue['id']}']")).to_be_visible(timeout=5000)
    expect(pill).to_be_hidden()


def test_with_the_socket_blocked_the_board_works_as_before(
    auth_page: Page, api_client: httpx.Client, board_project: dict
) -> None:
    page = auth_page
    page.add_init_script(
        "window.spRealtimeOptions = {backoffMinMs: 50, backoffMaxMs: 200, fallbackAfterFailures: 2,"
        " fallbackIntervalMs: 1000};"
    )
    errors: list[str] = []
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    pending: list[WebSocketRoute] = []

    def hold(ws: WebSocketRoute) -> None:
        pending.append(ws)

    page.route_web_socket("**/ws/", hold)
    issue = create_issue(api_client, board_project["key"], "Card without a socket")
    new_id = _status_id("New")

    page.goto(f"/projects/{board_project['key']}/issues/?view=board")
    for _ in range(150):
        while pending:
            pending.pop().close(code=1011, reason="blocked by the test")
        if page.locator("html").get_attribute("data-sp-realtime") == "fallback":
            break
        page.wait_for_timeout(100)
    expect(page.locator("html")).to_have_attribute("data-sp-realtime", "fallback")

    _patch(api_client, issue["key"], status_id=_status_id("In Progress"))
    page.wait_for_timeout(1500)
    # The board is the one the server rendered; the pill never shows; nothing failed.
    expect(_column(page, new_id).locator(f".kanban-card[data-issue-id='{issue['id']}']")).to_be_visible()
    expect(page.locator(".sp-live-pill")).to_be_hidden()
    expect(page.locator(".sp-live-status")).to_be_visible()
    assert not [e for e in errors if "WebSocket" not in e], errors


def test_the_board_and_the_pill_fit_a_phone(auth_page: Page, api_client: httpx.Client, board_project: dict) -> None:
    page = auth_page
    page.set_viewport_size({"width": 390, "height": 844})
    issue = create_issue(api_client, board_project["key"], "A card with a rather long subject on a narrow screen")
    page.goto(f"/projects/{board_project['key']}/issues/?view=board")
    _expect_online(page)
    _card(page, issue).hover()

    _patch(api_client, issue["key"], status_id=_status_id("In Progress"))
    pill = page.locator(".sp-live-pill")
    expect(pill).to_be_visible(timeout=5000)
    box = pill.bounding_box()
    assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390, box
    assert page.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 0

    pill.click()
    expect(_card(page, issue).locator(".sp-live-chip")).to_be_visible(timeout=5000)
    # The chip wraps inside its card (the card's column may sit off screen inside the scrolling board).
    chip = _card(page, issue).locator(".sp-live-chip").bounding_box()
    card = _card(page, issue).bounding_box()
    assert chip is not None and card is not None
    assert chip["x"] >= card["x"] and chip["x"] + chip["width"] <= card["x"] + card["width"], (chip, card)
    assert page.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 0
    if os.environ.get("SP_SHOT"):
        page.screenshot(path=f"{os.environ['SP_SHOT']}-live-board-390.png")


def test_a_burst_of_more_than_ten_changes_waits_behind_the_pill(
    auth_page: Page, api_client: httpx.Client, board_project: dict
) -> None:
    page = auth_page
    issues = [create_issue(api_client, board_project["key"], f"Burst card {n}") for n in range(11)]
    new_id, doing_id = _status_id("New"), _status_id("In Progress")
    page.goto(f"/projects/{board_project['key']}/issues/?view=board&board_per_col=25")
    _expect_online(page)
    _park_pointer(page)
    locks = {i["key"]: api_client.get(f"/api/v1/issues/{i['key']}/").json()["lock_version"] for i in issues}

    for issue in issues:
        resp = api_client.patch(
            f"/api/v1/issues/{issue['key']}/", json={"status_id": doing_id, "lock_version": locks[issue["key"]]}
        )
        assert resp.status_code == 200, resp.text

    pill = page.locator(".sp-live-pill")
    expect(pill).to_be_visible(timeout=5000)
    expect(pill).to_have_text("Board updated, 11 changes. Refresh")
    page.wait_for_timeout(2500)  # idle, pointer outside: a large batch still waits
    expect(_column(page, new_id).locator(".kanban-card")).to_have_count(11)

    pill.click()
    expect(_column(page, doing_id).locator(".kanban-card")).to_have_count(11, timeout=5000)
    expect(pill).to_be_hidden()
    # The focus stays near the board, not lost to the page body.
    assert page.evaluate("document.activeElement.classList.contains('sp-live-board-content')")
