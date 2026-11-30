"""The browser realtime client (``frontend/js/lib/realtime.js``) against a real server.

- A signed-in page reaches ``online`` (``<html data-sp-realtime>`` mirrors the
  ``realtime`` store); a subscribed topic receives a live event.
- An anonymous page never asks for a ticket and opens no socket.
- When the socket is closed under it, the client reconnects, subscribes again
  and calls every resync handler once; a handler that throws breaks neither
  the connection nor the other handlers.
- With the socket route blocked it falls back to polling, and returns to
  ``online`` (and stops polling) once the route works again.
- Under ``STEALTH_PREFIX`` the socket connects below the prefix.

The init script shortens the client's timings (``window.spRealtimeOptions``)
and records what the handlers saw in ``window.__rt``.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable

import httpx
import pytest
from playwright.sync_api import Page, WebSocketRoute, expect

from specivo.testing.e2e_base import E2E_STEALTH_PREFIX, create_issue, create_project

pytestmark = [pytest.mark.e2e]

_PROBES = """
window.spRealtimeOptions = {
    backoffMinMs: 50, backoffMaxMs: 300, fallbackAfterFailures: 3, fallbackIntervalMs: 1000
};
window.__rt = {resyncs: 0, polls: 0, events: [], states: []};
document.addEventListener('alpine:init', function () {
    spRealtime.onResync(function () { window.__rt.resyncs += 1; });
    spRealtime.onPoll(function () { window.__rt.polls += 1; });
    spRealtime.onState(function (state) { window.__rt.states.push(state); });
});
"""

_SUBSCRIBE = """
(topic) => {
    spRealtime.subscribe(topic, function () { throw new Error('a broken live component'); });
    spRealtime.subscribe(topic, function (event) { window.__rt.events.push(event.type); });
}
"""


def _html_state(page: Page) -> str:
    return page.locator("html").get_attribute("data-sp-realtime") or ""


def _expect_state(page: Page, state: str, timeout: float = 15000) -> None:
    expect(page.locator("html")).to_have_attribute("data-sp-realtime", state, timeout=timeout)


def _rt(page: Page, key: str) -> object:
    return page.evaluate(f"() => window.__rt.{key}")


def _wait_until(page: Page, check: Callable[[], bool], timeout: float = 10.0) -> None:
    """Poll *check*; waiting through the page lets Playwright run the socket route handlers meanwhile."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        page.wait_for_timeout(100)
    raise AssertionError("condition not met in time")


def _expect_live_event(page: Page, api: httpx.Client, project_key: str) -> None:
    """Create issues until the subscribed page has received an ``issue.created``.

    The subscribe is a round trip: an issue created before the hub holds the
    subscription is not delivered, so one attempt is not enough.
    """
    for n in range(10):
        create_issue(api, project_key, f"Live event {n}")
        try:
            _wait_until(page, lambda: "issue.created" in _rt(page, "events"), timeout=2)  # type: ignore[operator]
            return
        except AssertionError:
            continue
    raise AssertionError("no live event arrived")


class _SocketRelay:
    """Routes the page's sockets through Playwright: pass them to the server, or refuse them.

    A refused socket is closed from the test (``pump``), not inside the route
    handler: a Playwright call there would wait on the dispatcher that runs it.
    With ``accept_then_drop`` a refused socket first gets a ``ready``, like a
    server that accepts the ticket and drops the connection at once.
    """

    def __init__(self, page: Page) -> None:
        self.blocked = False
        self.accept_then_drop = False
        self.opened: list[WebSocketRoute] = []
        self.refused = 0
        self._pending: list[WebSocketRoute] = []
        page.route_web_socket("**/ws/", self._handle)

    def _handle(self, ws: WebSocketRoute) -> None:
        if self.blocked:
            self._pending.append(ws)
            return
        self.opened.append(ws)
        ws.connect_to_server()

    def pump(self) -> None:
        while self._pending:
            ws = self._pending.pop()
            if self.accept_then_drop:
                ws.send(json.dumps({"v": 1, "id": "R", "type": "ready", "payload": {"heartbeat_seconds": 25}}))
            ws.close(code=1011, reason="blocked by the test")
            self.refused += 1


def test_a_signed_in_page_goes_online_and_receives_events(admin_page: Page, api_client: httpx.Client) -> None:
    project = create_project(api_client, prefix="RTON")
    admin_page.add_init_script(_PROBES)

    admin_page.goto(f"/projects/{project['key']}/")

    _expect_state(admin_page, "online")
    admin_page.evaluate(_SUBSCRIBE, f"project:{project['key']}")
    _expect_live_event(admin_page, api_client, project["key"])
    assert _rt(admin_page, "resyncs") == 0
    assert _html_state(admin_page) == "online"


def test_an_anonymous_page_asks_for_no_ticket(browser, e2e_server: str, api_client: httpx.Client) -> None:
    current = api_client.get("/api/v1/admin/settings/anonymous-access/").json()
    if not current["enabled"]:
        confirm = [p["key"] for p in current["projects"]]
        resp = api_client.patch(
            "/api/v1/admin/settings/anonymous-access/", json={"enabled": True, "confirmed_projects": confirm}
        )
        assert resp.status_code == 200, resp.text
    context = browser.new_context(base_url=e2e_server)
    try:
        page = context.new_page()
        tickets: list[str] = []
        sockets: list[str] = []
        page.on("request", lambda r: tickets.append(r.url) if "/realtime/ticket/" in r.url else None)
        page.on("websocket", lambda ws: sockets.append(ws.url))

        page.goto("/projects/")
        page.wait_for_load_state("load")
        page.wait_for_function("() => window.spRealtime !== undefined")
        # The client would start on an idle callback (at most 2 s after load).
        page.wait_for_timeout(2500)

        assert page.locator('meta[name="sp-realtime"]').count() == 0
        assert page.evaluate("() => window.spRealtime.state") == "idle"
        assert tickets == []
        assert sockets == []
    finally:
        context.close()
        if not current["enabled"]:
            api_client.patch("/api/v1/admin/settings/anonymous-access/", json={"enabled": False})


def test_a_closed_socket_reconnects_subscribes_again_and_resyncs(admin_page: Page, api_client: httpx.Client) -> None:
    project = create_project(api_client, prefix="RTRE")
    admin_page.add_init_script(_PROBES)
    relay = _SocketRelay(admin_page)

    admin_page.goto(f"/projects/{project['key']}/")
    _expect_state(admin_page, "online")
    admin_page.evaluate(_SUBSCRIBE, f"project:{project['key']}")
    assert len(relay.opened) == 1

    relay.opened[0].close(code=4408, reason="closed by the test")

    _wait_until(admin_page, lambda: len(relay.opened) == 2)
    _wait_until(admin_page, lambda: _rt(admin_page, "resyncs") == 1)
    _expect_state(admin_page, "online")
    assert "reconnecting" in _rt(admin_page, "states")  # type: ignore[operator]
    # The topic was subscribed again on the new socket: its events arrive,
    # and the handler that throws did not stop the other one.
    _expect_live_event(admin_page, api_client, project["key"])
    assert _rt(admin_page, "resyncs") == 1
    assert _html_state(admin_page) == "online"


def test_a_blocked_socket_falls_back_to_polling_and_recovers(admin_page: Page) -> None:
    admin_page.add_init_script(_PROBES)
    relay = _SocketRelay(admin_page)
    relay.blocked = True

    admin_page.goto("/projects/")

    def fallen_back() -> bool:
        relay.pump()
        return _html_state(admin_page) == "fallback"

    _wait_until(admin_page, fallen_back, timeout=20)
    assert relay.refused >= 3
    _wait_until(admin_page, lambda: _rt(admin_page, "polls") >= 2)  # type: ignore[operator]

    relay.blocked = False

    def back_online() -> bool:
        relay.pump()  # a socket refused just before the switch
        return _html_state(admin_page) == "online"

    _wait_until(admin_page, back_online, timeout=20)
    _wait_until(admin_page, lambda: _rt(admin_page, "resyncs") == 1)
    polls = _rt(admin_page, "polls")
    admin_page.wait_for_timeout(2500)
    assert _rt(admin_page, "polls") == polls
    assert _html_state(admin_page) == "online"


def test_a_server_that_drops_right_after_ready_leads_to_backoff_and_fallback(admin_page: Page) -> None:
    admin_page.add_init_script(_PROBES)
    relay = _SocketRelay(admin_page)
    relay.blocked = True
    relay.accept_then_drop = True

    admin_page.goto("/projects/")

    def fallen_back() -> bool:
        relay.pump()
        return _html_state(admin_page) == "fallback"

    _wait_until(admin_page, fallen_back, timeout=20)
    # Each attempt reached "ready", yet a connection that ends at once is a
    # failed attempt: three of them (the test's fallbackAfterFailures), not a loop.
    assert "online" in _rt(admin_page, "states")  # type: ignore[operator]
    assert 3 <= relay.refused <= 4
    attempts = relay.refused
    admin_page.wait_for_timeout(1500)
    relay.pump()
    # In fallback the socket is retried only every fallbackIntervalMs (1 s here).
    assert relay.refused - attempts <= 2
    assert _html_state(admin_page) == "fallback"


def test_the_socket_connects_under_the_stealth_prefix(prefixed_admin_page: Page, e2e_prefixed_server: str) -> None:
    sockets: list[str] = []
    prefixed_admin_page.on("websocket", lambda ws: sockets.append(ws.url))

    prefixed_admin_page.goto(f"{e2e_prefixed_server}/projects/")

    _expect_state(prefixed_admin_page, "online")
    assert sockets
    assert all(f"{E2E_STEALTH_PREFIX}/ws/" in url for url in sockets)
