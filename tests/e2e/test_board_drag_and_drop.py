"""Drag and drop between status lanes on the issue board, against a real server.

``e2e_user`` is a Developer in the project, so the seeded default workflow
applies to them (New -> In Progress or Rejected, but not straight to
Resolved). The admin watches the same board in a second browser context:

- dragging a card onto an allowed lane moves it, the move is saved, and the
  other browser sees it live;
- a forbidden lane is dimmed and refuses the drop: the card stays;
- the "Move to…" menu moves a card with the keyboard;
- on a phone (390 px, touch) a press and hold picks the card up.
"""

from __future__ import annotations

import asyncio
import os
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import asyncpg
import httpx
import pytest
from playwright.sync_api import Browser, Locator, Page, Route, expect

from specivo.testing.e2e_base import create_issue, create_project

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

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _run()).result()


def _status_id(name: str) -> int:
    return int(_db_value("SELECT id FROM issue_statuses WHERE name = $1", name))  # type: ignore[call-overload]


@pytest.fixture
def dnd_project(api_client: httpx.Client) -> dict:
    """A project where the watching user is a Developer (default workflow applies)."""
    project = create_project(api_client, prefix="DND")
    role_id = _db_value("SELECT id FROM roles WHERE name = 'Developer'")
    assert role_id is not None, "the seeded Developer role is missing"
    user_id = _db_value("SELECT id FROM users WHERE lower(login) = $1", USER_LOGIN)
    resp = api_client.post(
        f"/api/v1/projects/{project['key']}/members/", json={"user_id": user_id, "role_ids": [role_id]}
    )
    assert resp.status_code in (200, 201), resp.text
    return project


def _lane(page: Page, status_id: int) -> Locator:
    return page.locator(f".kanban-column[data-status-id='{status_id}']")


def _card(page: Page, issue: dict) -> Locator:
    return page.locator(f".kanban-item .kanban-card[data-issue-id='{issue['id']}']")


def _online(page: Page) -> None:
    expect(page.locator("html")).to_have_attribute("data-sp-realtime", "online", timeout=15000)


def _point(locator: Locator) -> tuple[float, float]:
    locator.scroll_into_view_if_needed()
    box = locator.bounding_box()
    assert box is not None
    return box["x"] + box["width"] / 2, box["y"] + min(20, box["height"] / 2)


def _press(page: Page, card: Locator) -> tuple[float, float]:
    x, y = _point(card)
    page.mouse.move(x, y)
    page.mouse.down()
    return x, y


def _pick_up(page: Page, x: float, y: float) -> None:
    page.mouse.move(x + 20, y + 10, steps=4)
    expect(page.locator(".sp-dnd-ghost")).to_have_count(1)


def _drop(page: Page, lane: Locator) -> None:
    page.mouse.move(*_point(lane.locator(".kanban-cards")), steps=12)
    page.mouse.up()


def test_a_drag_moves_the_card_and_the_other_browser_sees_it(
    auth_page: Page, admin_page: Page, api_client: httpx.Client, dnd_project: dict
) -> None:
    key = dnd_project["key"]
    issue = create_issue(api_client, key, "Drag me to In Progress")
    new_id, doing_id, resolved_id = _status_id("New"), _status_id("In Progress"), _status_id("Resolved")
    url = f"/projects/{key}/issues/?view=board"
    for page in (auth_page, admin_page):
        page.set_viewport_size({"width": 1400, "height": 900})
        page.goto(url)
        _online(page)
    admin_page.mouse.move(5, 5)

    page = auth_page
    card = _card(page, issue)
    allowed = card.get_attribute("data-allowed").split(",")
    assert str(doing_id) in allowed and str(resolved_id) not in allowed

    _pick_up(page, *_press(page, card))
    _drop(page, _lane(page, doing_id))
    moved = _lane(page, doing_id).locator(f".kanban-card[data-issue-id='{issue['id']}']")
    expect(moved).to_be_visible(timeout=5000)
    expect(_lane(page, new_id).locator(".kanban-card")).to_have_count(0)
    expect(page.locator("[data-lane-announce]")).to_contain_text("moved to In Progress")
    expect(_lane(page, doing_id).locator(".kanban-count")).to_have_text("1")
    assert page.url.endswith(url)  # no navigation

    saved = api_client.get(f"/api/v1/issues/{issue['key']}/").json()
    assert saved["status"]["id"] == doing_id

    # The other browser sees the move live, with who made it.
    watched = _lane(admin_page, doing_id).locator(f".kanban-card[data-issue-id='{issue['id']}']")
    expect(watched).to_be_visible(timeout=8000)
    expect(watched.locator(".sp-live-chip")).to_contain_text("moved this to In Progress")
    # The mover's own board shows no "moved by" chip and no pill for their own change,
    # also once the echo of that change has come in (the admin's board above got it).
    page.wait_for_timeout(1500)
    expect(moved.locator(".sp-live-chip")).to_have_count(0)
    expect(page.locator(".sp-live-pill")).to_be_hidden()


def test_a_forbidden_lane_refuses_the_drop(auth_page: Page, api_client: httpx.Client, dnd_project: dict) -> None:
    key = dnd_project["key"]
    issue = create_issue(api_client, key, "Not straight to Resolved")
    new_id, resolved_id = _status_id("New"), _status_id("Resolved")
    page = auth_page
    page.set_viewport_size({"width": 1400, "height": 900})
    page.goto(f"/projects/{key}/issues/?view=board")
    _online(page)
    card = _card(page, issue)
    target = _lane(page, resolved_id)
    _pick_up(page, *_press(page, card))
    # While dragging, the forbidden lane is dimmed and an allowed one outlined.
    expect(target).to_have_class(re.compile(r"\bsp-lane-drop-no\b"))
    expect(target).to_have_attribute("aria-disabled", "true")
    expect(_lane(page, _status_id("In Progress"))).to_have_class(re.compile(r"\bsp-lane-drop-ok\b"))
    _drop(page, target)
    expect(_lane(page, new_id).locator(f".kanban-card[data-issue-id='{issue['id']}']")).to_be_visible()
    expect(target.locator(".kanban-card")).to_have_count(0)
    assert api_client.get(f"/api/v1/issues/{issue['key']}/").json()["status"]["id"] == new_id


def test_a_pending_live_refresh_waits_for_the_pointer_gesture(
    auth_page: Page, api_client: httpx.Client, dnd_project: dict
) -> None:
    key = dnd_project["key"]
    issue = create_issue(api_client, key, "Card to drag")
    doing_id = _status_id("In Progress")
    page = auth_page
    page.set_viewport_size({"width": 1400, "height": 900})
    page.goto(f"/projects/{key}/issues/?view=board")
    _online(page)
    card = _card(page, issue)
    card.hover()
    other = create_issue(api_client, key, "Arrives during the drag")
    pill = page.locator(".sp-live-pill")
    expect(pill).to_be_visible()
    fragment_url = page.locator(".sp-live-board").get_attribute("data-fragment-url")
    assert fragment_url is not None
    fragment_path = urlsplit(fragment_url).path
    delayed: list[Route] = []

    def delay_fragment(route: Route) -> None:
        delayed.append(route)

    page.route(lambda url: urlsplit(url).path == fragment_path, delay_fragment, times=1)
    with page.expect_request(lambda request: urlsplit(request.url).path == fragment_path):
        pill.click()
    expect(pill).to_be_hidden()

    x, y = _press(page, card)
    [response_route] = delayed
    response_route.continue_()
    # The response was processed and put back behind the pill during the press.
    expect(pill).to_be_visible()
    expect(_card(page, other)).to_have_count(0)
    _pick_up(page, x, y)
    _drop(page, _lane(page, doing_id))

    expect(page.locator("[data-lane-announce]")).to_contain_text("moved to In Progress")
    expect(_lane(page, doing_id).locator(".kanban-card")).to_have_count(1)
    expect(_card(page, other)).to_be_visible()
    assert api_client.get(f"/api/v1/issues/{issue['key']}/").json()["status"]["id"] == doing_id


def test_the_move_to_menu_moves_a_card_with_the_keyboard(
    auth_page: Page, api_client: httpx.Client, dnd_project: dict
) -> None:
    key = dnd_project["key"]
    issue = create_issue(api_client, key, "Keyboard move")
    doing_id = _status_id("In Progress")
    page = auth_page
    page.goto(f"/projects/{key}/issues/?view=board")
    _online(page)
    button = page.locator(f".kanban-move-btn[data-move-for='{issue['id']}']")
    button.focus()
    page.keyboard.press("Enter")
    menu = page.locator(".sp-dnd-menu")
    expect(menu).to_be_visible()
    items = menu.locator("[role=menuitem]")
    expect(items).to_have_text(["In Progress", "Rejected"])
    expect(items.first).to_be_focused()
    page.keyboard.press("Escape")
    expect(menu).to_have_count(0)
    expect(button).to_be_focused()

    page.keyboard.press("Enter")
    page.keyboard.press("Enter")  # In Progress, the first item
    expect(_lane(page, doing_id).locator(f".kanban-card[data-issue-id='{issue['id']}']")).to_be_visible(timeout=5000)
    expect(page.locator("[data-lane-announce]")).to_contain_text("moved to In Progress")
    # The focus follows the card into its new lane.
    expect(page.locator(f".kanban-move-btn[data-move-for='{issue['id']}']")).to_be_focused(timeout=5000)


def test_a_press_and_hold_moves_a_card_on_a_phone(
    browser: Browser, e2e_server: str, _user_auth: tuple[str, list[dict]], api_client: httpx.Client, dnd_project: dict
) -> None:
    key = dnd_project["key"]
    issue = create_issue(api_client, key, "Touch move")
    doing_id = _status_id("In Progress")
    context = browser.new_context(
        base_url=e2e_server, viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True
    )
    context.add_cookies(_user_auth[1])
    page = context.new_page()
    try:
        page.goto(f"/projects/{key}/issues/?view=board")
        _online(page)
        assert page.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 0
        card = _card(page, issue)
        target = _lane(page, doing_id)
        x, y = _point(card)
        # A press and hold with a touch pointer, then a move onto the lane and a release.
        page.evaluate(
            """([x, y]) => {
                const el = document.elementFromPoint(x, y);
                el.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true, pointerId: 7, pointerType: 'touch',
                    isPrimary: true, button: 0, clientX: x, clientY: y}));
            }""",
            [x, y],
        )
        expect(page.locator(".sp-dnd-ghost")).to_have_count(1)
        tx, ty = _point(target.locator(".kanban-cards"))
        page.evaluate(
            """([tx, ty]) => {
                for (const type of ['pointermove', 'pointerup']) {
                    document.dispatchEvent(new PointerEvent(type, {bubbles: true, pointerId: 7, pointerType: 'touch',
                        isPrimary: true, button: 0, clientX: tx, clientY: ty}));
                }
            }""",
            [tx, ty],
        )
        expect(target.locator(f".kanban-card[data-issue-id='{issue['id']}']")).to_be_visible(timeout=5000)
        expect(page.locator(".sp-dnd-ghost")).to_have_count(0)
        expect(page.locator("[data-lane-announce]")).to_contain_text("moved to In Progress")
        # The "Move to…" button is a usable touch target and its menu fits the screen.
        button = page.locator(f".kanban-move-btn[data-move-for='{issue['id']}']")
        bb = button.bounding_box()
        assert bb and bb["width"] >= 36 and bb["height"] >= 36
        button.tap()
        menu = page.locator(".sp-dnd-menu")
        expect(menu).to_be_visible()
        mb = menu.bounding_box()
        assert mb and mb["width"] <= 390
        assert page.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 0
    finally:
        context.close()


@pytest.mark.parametrize("keep_focus", [False, True])
def test_a_touch_swipe_releases_the_live_board_despite_sticky_hover(
    browser: Browser,
    e2e_server: str,
    _user_auth: tuple[str, list[dict]],
    api_client: httpx.Client,
    dnd_project: dict,
    keep_focus: bool,
) -> None:
    key = dnd_project["key"]
    issue = create_issue(api_client, key, "Swipe over this card")
    doing_id = _status_id("In Progress")
    context = browser.new_context(
        base_url=e2e_server, viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True
    )
    context.add_cookies(_user_auth[1])
    page = context.new_page()
    try:
        page.goto(f"/projects/{key}/issues/?view=board")
        _online(page)
        card = _card(page, issue)
        expect(card).to_have_class(re.compile(r"\bkanban-card-movable\b"))
        if keep_focus:
            card.focus()
        # Keep :hover in place while sending touch pointer events, as on mobile browsers with sticky hover.
        x, y = _point(card)
        page.mouse.move(x, y)
        assert page.locator(".sp-live-board-content").evaluate("el => el.matches(':hover')")
        card.evaluate(
            """(el, [x, y]) => {
                const pointer = {bubbles: true, pointerId: 7, pointerType: 'touch', isPrimary: true, button: 0};
                el.dispatchEvent(new PointerEvent('pointerdown', {...pointer, clientX: x, clientY: y}));
                el.dispatchEvent(new PointerEvent('pointermove', {...pointer, clientX: x + 24, clientY: y}));
                el.dispatchEvent(new PointerEvent('pointerup', {...pointer, clientX: x + 24, clientY: y}));
            }""",
            [x, y],
        )
        expect(page.locator(".sp-dnd-ghost")).to_have_count(0)
        response = api_client.patch(
            f"/api/v1/issues/{issue['key']}/", json={"status_id": doing_id, "lock_version": issue["lock_version"]}
        )
        assert response.status_code == 200, response.text
        if keep_focus:
            expect(page.locator(".sp-live-pill")).to_be_visible(timeout=5000)
            card.evaluate("el => el.blur()")
        expect(_lane(page, doing_id).locator(f".kanban-card[data-issue-id='{issue['id']}']")).to_be_visible(
            timeout=5000
        )
    finally:
        context.close()
