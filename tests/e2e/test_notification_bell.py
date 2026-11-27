"""The notification bell in the header, against a real server, with two users.

The admin (``api_client``) acts: it mentions ``e2e_user`` in comments. The
user watches in the browser (``auth_page``, or two contexts of their own):

- the badge appears without a reload, the button's name says the count, the
  live region announces it, and the open popup shows the mention first with
  its kind marker; following the item marks it read;
- "Mark read" and "Mark all read" in the popup, and a read in one tab
  updating the badge in another;
- the popup lists at most 8 items and always links to the full page;
- with the socket route blocked the badge still updates by polling;
- keyboard: Enter opens, Escape closes and gives focus back to the bell;
- the header and the popup fit at 1440 px and 390 px.

The init script shortens the realtime client's timings for the fallback test
only; every other test runs the client as shipped.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor

import asyncpg
import httpx
import pytest
from playwright.sync_api import BrowserContext, Locator, Page, WebSocketRoute, expect

from specivo.testing.e2e_base import create_issue, create_project

pytestmark = [pytest.mark.e2e]

USER_LOGIN = "e2e_user"
_UNREAD = re.compile(r"\bsp-notif-unread\b")

_FAST_FALLBACK = """
window.spRealtimeOptions = {
    backoffMinMs: 50, backoffMaxMs: 200, fallbackAfterFailures: 2, fallbackIntervalMs: 1000
};
"""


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


@pytest.fixture
def user_api(e2e_server: str, _user_auth: tuple[str, list[dict]]) -> Generator[httpx.Client, None, None]:
    """The watching user's own API client; starts every test with an empty inbox (all done)."""
    token, _ = _user_auth
    client = httpx.Client(base_url=e2e_server, timeout=10, headers={"Authorization": f"Bearer {token}"})
    resp = client.post("/api/v1/notifications/bulk/", json={"action": "done", "filter": {"state": "inbox"}})
    assert resp.status_code == 200, resp.text
    yield client
    client.close()


@pytest.fixture
def bell_project(api_client: httpx.Client) -> dict:
    """A project the watching user is a member of, so a mention reaches them."""
    project = create_project(api_client, prefix="BELL")
    role_id = _db_value(
        "INSERT INTO roles (name, permissions) VALUES ($1, '[\"view_issues\"]'::jsonb) RETURNING id",
        f"Bell {project['key']}",
    )
    user_id = _db_value("SELECT id FROM users WHERE lower(login) = $1", USER_LOGIN)
    resp = api_client.post(
        f"/api/v1/projects/{project['key']}/members/", json={"user_id": user_id, "role_ids": [role_id]}
    )
    assert resp.status_code in (200, 201), resp.text
    return project


def _mention(api: httpx.Client, project_key: str, subject: str) -> dict:
    """A new issue whose comment mentions the watching user."""
    issue = create_issue(api, project_key, subject)
    resp = api.post(f"/api/v1/issues/{issue['key']}/journals/", json={"notes": f"Could you check this, @{USER_LOGIN}?"})
    assert resp.status_code == 201, resp.text
    return issue


def _bell(page: Page) -> Locator:
    return page.locator(".sp-notif-bell-btn")


def _badge(page: Page) -> Locator:
    return page.locator(".sp-notif-badge")


def _items(page: Page) -> Locator:
    return page.locator("#sp-notif-popup .sp-notif-item")


def _open_popup(page: Page) -> None:
    _bell(page).click()
    expect(page.locator("#sp-notif-popup")).to_be_visible()
    expect(page.locator("#sp-notif-popup .sp-notif-popup-body .sp-notif-popup-footer a")).to_be_visible()


def _expect_online(page: Page) -> None:
    expect(page.locator("html")).to_have_attribute("data-sp-realtime", "online", timeout=15000)


def test_a_mention_arrives_live_and_opening_it_marks_it_read(
    auth_page: Page, api_client: httpx.Client, user_api: httpx.Client, bell_project: dict
) -> None:
    page = auth_page
    page.goto(f"/projects/{bell_project['key']}/")
    _expect_online(page)
    expect(_badge(page)).to_be_hidden()
    expect(_bell(page)).to_have_attribute("aria-label", "Notifications")

    issue = _mention(api_client, bell_project["key"], "Mentioned live")

    expect(_badge(page)).to_have_text("1", timeout=5000)
    expect(_badge(page)).to_be_visible()
    expect(_bell(page)).to_have_attribute("aria-label", "Notifications, 1 unread")
    expect(page.locator(".sp-notif-bell [aria-live='polite']")).to_have_text("1 unread notification")

    _open_popup(page)
    first = _items(page).first
    expect(first).to_have_attribute("data-notif-kind", "mention")
    expect(first).to_have_class(_UNREAD)
    expect(first).to_have_class(re.compile(r"\bsp-notif-direct\b"))
    expect(first.locator(".sp-notif-kind")).to_be_visible()
    expect(first.locator(".sp-notif-subject")).to_contain_text("Mentioned live")

    first.locator(".sp-notif-link").click()
    page.wait_for_url(re.compile(rf"/issue/{issue['key']}/"))
    expect(_badge(page)).to_be_hidden()
    assert user_api.get("/api/v1/notifications/counts/").json()["total"] == 0


def test_the_open_popup_takes_new_items_and_marks_them_read(
    auth_page: Page, api_client: httpx.Client, user_api: httpx.Client, bell_project: dict
) -> None:
    page = auth_page
    _mention(api_client, bell_project["key"], "Older mention one")
    _mention(api_client, bell_project["key"], "Older mention two")
    page.goto(f"/projects/{bell_project['key']}/")
    expect(_badge(page)).to_have_text("2")  # rendered by the server
    _expect_online(page)

    _open_popup(page)
    expect(_items(page)).to_have_count(2)
    page.mouse.move(5, 400)  # the pointer leaves the popup, so a live change may refresh the list

    _mention(api_client, bell_project["key"], "Brand new mention")
    expect(_items(page).first.locator(".sp-notif-subject")).to_contain_text("Brand new mention", timeout=5000)
    expect(_badge(page)).to_have_text("3")

    # "Mark read" marks one in place; the focus stays in the list.
    _items(page).first.locator("[data-notif-action='read']").click()
    expect(_items(page).first).not_to_have_class(_UNREAD)
    expect(_badge(page)).to_have_text("2")
    expect(_items(page).first.locator(".sp-notif-link")).to_be_focused()

    page.locator(".sp-notif-mark-all").click()
    expect(_badge(page)).to_be_hidden()
    expect(page.locator("#sp-notif-popup .sp-notif-unread")).to_have_count(0)
    assert user_api.get("/api/v1/notifications/counts/").json()["total"] == 0


def test_a_read_in_one_tab_updates_the_badge_in_another(
    auth_context: BrowserContext,
    browser,
    e2e_server: str,
    _user_auth: tuple[str, list[dict]],
    api_client: httpx.Client,
    user_api: httpx.Client,
    bell_project: dict,
) -> None:
    _mention(api_client, bell_project["key"], "Cross tab mention")
    first = auth_context.new_page()
    # A second browser context of the same user: another window.
    other_context = browser.new_context(base_url=e2e_server)
    other_context.add_cookies(_user_auth[1])
    try:
        second = other_context.new_page()
        for page in (first, second):
            page.goto(f"/projects/{bell_project['key']}/")
            expect(_badge(page)).to_have_text("1")
            _expect_online(page)

        _open_popup(first)
        first.locator("#sp-notif-popup [data-notif-action='read']").first.click()
        expect(_badge(first)).to_be_hidden()
        expect(_badge(second)).to_be_hidden(timeout=5000)
    finally:
        other_context.close()


def test_the_popup_lists_at_most_eight_and_links_to_the_page(
    auth_page: Page, api_client: httpx.Client, user_api: httpx.Client, bell_project: dict
) -> None:
    for n in range(9):
        _mention(api_client, bell_project["key"], f"Many mentions {n}")
    page = auth_page
    page.goto(f"/projects/{bell_project['key']}/")
    expect(_badge(page)).to_have_text("9")

    _open_popup(page)
    expect(_items(page)).to_have_count(8)
    expect(_items(page).first.locator(".sp-notif-subject")).to_contain_text("Many mentions 8")
    link = page.locator("#sp-notif-popup .sp-notif-popup-body .sp-notif-popup-footer a")
    expect(link).to_have_attribute("href", "/my/notifications/")


def test_with_the_socket_blocked_the_badge_updates_by_polling(
    auth_page: Page, api_client: httpx.Client, user_api: httpx.Client, bell_project: dict
) -> None:
    page = auth_page
    page.add_init_script(_FAST_FALLBACK)
    # Refused sockets are closed from the test, not in the route handler:
    # a Playwright call there would wait on the dispatcher that runs it.
    pending: list[WebSocketRoute] = []

    def hold(ws: WebSocketRoute) -> None:
        pending.append(ws)

    page.route_web_socket("**/ws/", hold)
    page.goto(f"/projects/{bell_project['key']}/")

    def refuse_until(state: str, timeout_ms: int) -> None:
        for _ in range(timeout_ms // 100):
            while pending:
                pending.pop().close(code=1011, reason="blocked by the test")
            if page.locator("html").get_attribute("data-sp-realtime") == state:
                return
            page.wait_for_timeout(100)
        raise AssertionError(f"never reached {state}")

    refuse_until("fallback", 15000)

    _mention(api_client, bell_project["key"], "Polled mention")

    for _ in range(100):
        while pending:
            pending.pop().close(code=1011, reason="blocked by the test")
        if _badge(page).text_content() == "1" and _badge(page).is_visible():
            break
        page.wait_for_timeout(100)
    expect(_badge(page)).to_have_text("1", timeout=1000)
    expect(page.locator("html")).to_have_attribute("data-sp-realtime", "fallback")


def test_the_keyboard_opens_and_escape_closes_back_to_the_bell(
    auth_page: Page, api_client: httpx.Client, user_api: httpx.Client, bell_project: dict
) -> None:
    _mention(api_client, bell_project["key"], "Keyboard mention")
    page = auth_page
    page.goto(f"/projects/{bell_project['key']}/")
    bell = _bell(page)
    expect(bell).to_have_attribute("aria-label", "Notifications, 1 unread")

    bell.focus()
    page.keyboard.press("Enter")
    expect(page.locator("#sp-notif-popup")).to_be_visible()
    expect(bell).to_have_attribute("aria-expanded", "true")
    expect(_items(page)).to_have_count(1)

    # Tab walks into the popup: "Mark all read", then the item's link and its control.
    page.keyboard.press("Tab")
    expect(page.locator(".sp-notif-mark-all")).to_be_focused()
    page.keyboard.press("Tab")
    expect(_items(page).first.locator(".sp-notif-link")).to_be_focused()
    page.keyboard.press("Tab")
    expect(_items(page).first.locator("[data-notif-action='read']")).to_be_focused()

    page.keyboard.press("Escape")
    expect(page.locator("#sp-notif-popup")).to_be_hidden()
    expect(bell).to_be_focused()
    expect(bell).to_have_attribute("aria-expanded", "false")


@pytest.mark.parametrize("width", [1440, 390], ids=["desktop", "phone"])
def test_the_header_and_the_popup_fit_the_viewport(
    auth_page: Page, api_client: httpx.Client, user_api: httpx.Client, bell_project: dict, width: int
) -> None:
    _mention(api_client, bell_project["key"], "A mention with a rather long subject that has to wrap or be cut short")
    page = auth_page
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(f"/projects/{bell_project['key']}/")

    bell_box = _bell(page).bounding_box()
    assert bell_box and bell_box["x"] + bell_box["width"] <= width

    _open_popup(page)
    expect(_items(page)).to_have_count(1)
    box = page.locator("#sp-notif-popup").bounding_box()
    assert box is not None
    assert box["x"] >= 0 and box["x"] + box["width"] <= width, box
    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 0
    if os.environ.get("SP_SHOT"):
        page.screenshot(path=f"{os.environ['SP_SHOT']}-bell-{width}.png")


def test_mark_all_read_applies_a_change_held_back_while_the_pointer_was_in_the_list(
    auth_page: Page, api_client: httpx.Client, user_api: httpx.Client, bell_project: dict
) -> None:
    _mention(api_client, bell_project["key"], "Held list first")
    page = auth_page
    page.goto(f"/projects/{bell_project['key']}/")
    _expect_online(page)
    _open_popup(page)
    expect(_items(page)).to_have_count(1)
    _items(page).first.hover()  # the pointer rests in the list: a live change waits

    _mention(api_client, bell_project["key"], "Held list second")
    expect(_badge(page)).to_have_text("2", timeout=5000)
    expect(_items(page)).to_have_count(1)

    # From the keyboard, so the pointer stays in the list and keeps holding it.
    page.locator(".sp-notif-mark-all").focus()
    page.keyboard.press("Enter")
    expect(_badge(page)).to_be_hidden()
    expect(_items(page)).to_have_count(2)
    expect(_items(page).first.locator(".sp-notif-subject")).to_contain_text("Held list second")
    expect(page.locator("#sp-notif-popup .sp-notif-unread")).to_have_count(0)


def test_an_error_page_without_a_session_has_no_bell_and_asks_for_no_count(browser, e2e_server: str) -> None:
    context = browser.new_context(base_url=e2e_server)
    try:
        page = context.new_page()
        counts: list[str] = []
        page.on("request", lambda r: counts.append(r.url) if "/notifications/counts/" in r.url else None)

        resp = page.goto("/no-such-page/")
        assert resp is not None and resp.status == 404
        page.wait_for_load_state("load")
        page.wait_for_timeout(1500)

        expect(page.locator(".sp-notif-bell")).to_have_count(0)
        assert counts == []
    finally:
        context.close()
