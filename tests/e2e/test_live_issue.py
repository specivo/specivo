"""The issue page's live indicator against a real server, with two browser contexts.

``e2e_user`` (B, ``auth_page``) has the issue open; the admin (A) changes it,
in a browser of its own (``admin_page``) or through the API:

- a comment by A shows the "new updates" pill; the page does not scroll, B's
  half-written comment stays, and a click on the pill loads A's comment;
- a field change by A (status, title, description) turns the same pill, the
  one notice, into "This issue was changed. Show the latest version"; its
  click reloads the page, asking first while B has unsaved input, and shows
  the new values with the focus on the title;
- B's own comment, made in another tab, shows nothing in either tab;
- a reply B is writing in the activity is not replaced without asking;
- a private note reaches a reader of private notes and not B;
- a deleted issue says it is no longer available;
- with the WebSocket route blocked the page behaves as before.
"""

from __future__ import annotations

import asyncio
import os
import re
from concurrent.futures import ThreadPoolExecutor

import asyncpg
import httpx
import pytest
from playwright.sync_api import Page, WebSocketRoute, expect

from specivo.testing.e2e_base import create_issue, create_project, unique_key

pytestmark = [pytest.mark.e2e]

USER_LOGIN = "e2e_user"
PILL = "[data-testid='live-issue-pill']"
# Any banner but the gone notice would be a second notice about a change (the "changed" banner is gone).
OTHER_BANNERS = ".sp-live-banner:not([data-testid='live-issue-gone'])"
CHANGED_TEXT = "This issue was changed. Show the latest version"
GONE = "[data-testid='live-issue-gone']"
COMPOSER = "[data-testid='comment-composer'] textarea"
LIVE_REGION = ".sp-live-issue > [aria-live='polite']"


def _run(coro_factory):  # type: ignore[no-untyped-def]
    # pytest-playwright runs an event loop of its own; use a fresh one elsewhere.
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro_factory()).result()


def _db_value(sql: str, *args: object) -> object:
    url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")

    async def _query() -> object:
        conn = await asyncpg.connect(url)
        try:
            return await conn.fetchval(sql, *args)
        finally:
            await conn.close()

    return _run(_query)


def _status_id(name: str) -> int:
    value = _db_value("SELECT id FROM issue_statuses WHERE name = $1", name)
    assert value is not None, name
    return int(value)  # type: ignore[call-overload]


@pytest.fixture
def live_project(api_client: httpx.Client) -> dict:
    """A project where B may read and comment, but not read private notes."""
    project = create_project(api_client, prefix="LIVI")
    role_id = _db_value(
        "INSERT INTO roles (name, permissions, issues_visibility) "
        "VALUES ($1, '[\"view_issues\", \"add_issue_notes\"]'::jsonb, 'all') RETURNING id",
        f"Live issue {project['key']}",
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


def _comment(api: httpx.Client, key: str, notes: str) -> dict:
    resp = api.post(f"/api/v1/issues/{key}/journals/", json={"notes": notes})
    assert resp.status_code == 201, resp.text
    return resp.json()


def _open(page: Page, key: str) -> None:
    page.goto(f"/issue/{key}/")
    expect(page.locator("html")).to_have_attribute("data-sp-realtime", "online", timeout=15000)
    # Events reach the page once the server has confirmed the subscription.
    page.wait_for_function("t => window.spRealtime.isSubscribed(t)", arg=f"issue:{key}", timeout=15000)


def _comment_in_browser(page: Page, text: str) -> None:
    page.locator(COMPOSER).fill(text)
    with page.expect_navigation():
        page.locator("[data-testid='comment-composer'] [data-testid='comment-submit']").click()


def test_a_comment_by_someone_else_shows_the_pill_and_keeps_the_draft(
    auth_page: Page, admin_page: Page, api_client: httpx.Client, live_project: dict
) -> None:
    page = auth_page
    page.set_viewport_size({"width": 1100, "height": 700})
    issue = create_issue(api_client, live_project["key"], "Issue with a live pill", description="Line\n\n" * 40)
    _open(page, issue["key"])
    _open(admin_page, issue["key"])

    page.locator(COMPOSER).fill("A half-written thought")
    page.locator(COMPOSER).focus()
    page.evaluate("window.scrollTo({top: 400, behavior: 'instant'})")
    page.wait_for_timeout(1000)  # the page settles (fonts, lazy content) before the reference is taken
    scroll = page.evaluate("window.scrollY")
    assert scroll > 0
    composer_top = page.locator(COMPOSER).bounding_box()["y"]  # type: ignore[index]

    _comment_in_browser(admin_page, "Remote comment from the admin")

    pill = page.locator(PILL)
    expect(pill).to_be_visible(timeout=5000)
    expect(pill).to_have_text("1 new update. Show")
    expect(page.locator(LIVE_REGION)).to_have_text("There are new updates on this issue.", timeout=5000)
    assert _visible_notices(page) == 1
    # Nothing moved: the scroll position, the focus and the draft are as they were.
    assert page.evaluate("window.scrollY") == scroll
    assert abs(page.locator(COMPOSER).bounding_box()["y"] - composer_top) < 1  # type: ignore[index]
    expect(page.locator(COMPOSER)).to_be_focused()
    expect(page.locator(COMPOSER)).to_have_value("A half-written thought")
    expect(page.locator("#issue-activity")).not_to_contain_text("Remote comment from the admin")

    pill.click()
    expect(page.locator("#issue-activity")).to_contain_text("Remote comment from the admin", timeout=5000)
    expect(pill).to_be_hidden()
    expect(page.locator(COMPOSER)).to_have_value("A half-written thought")


def test_a_status_change_turns_the_pill_into_the_full_reload(
    auth_page: Page, api_client: httpx.Client, live_project: dict
) -> None:
    page = auth_page
    issue = create_issue(api_client, live_project["key"], "Issue whose status changes")
    _open(page, issue["key"])
    page.locator(COMPOSER).fill("Unsaved words")

    # A comment first: the pill counts it and would load only the activity.
    _comment(api_client, issue["key"], "A comment before the status change")
    pill = page.locator(PILL)
    expect(pill).to_have_text("1 new update. Show", timeout=5000)

    _patch(api_client, issue["key"], status_id=_status_id("In Progress"))

    # The same pill, still the only notice, now offers the whole issue; it names no field and no person.
    expect(pill).to_have_text(CHANGED_TEXT, timeout=5000)
    assert _visible_notices(page) == 1
    expect(page.locator(LIVE_REGION)).to_contain_text("This issue was changed by someone else.", timeout=5000)

    # With unsaved input the click asks first; declining keeps the page and the draft.
    messages: list[str] = []

    def decline(dialog) -> None:  # type: ignore[no-untyped-def]
        messages.append(dialog.message)
        dialog.dismiss()

    page.once("dialog", decline)
    pill.click()
    page.wait_for_timeout(300)
    assert messages == ["You have unsaved changes on this page. Reload anyway and lose them?"]
    expect(page.locator(COMPOSER)).to_have_value("Unsaved words")
    expect(pill).to_have_text(CHANGED_TEXT)

    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_navigation():
        pill.click()
    expect(page.locator(".issue-key-line .badge-status")).to_have_text("In Progress")
    expect(page.locator("#issue-activity")).to_contain_text("A comment before the status change")
    expect(pill).to_be_hidden()


def _visible_notices(page: Page) -> int:
    """How many live notices about a change (the pill, any banner but the gone one) are on screen."""
    return page.locator(f"{PILL}:visible, {OTHER_BANNERS}:visible").count()


def test_an_edit_of_title_and_description_shows_one_notice_that_refreshes_them(
    auth_page: Page, api_client: httpx.Client, live_project: dict
) -> None:
    """Someone else rewrites the title and the description: one notice, and its one action shows both."""
    page = auth_page
    page.set_viewport_size({"width": 1100, "height": 700})
    # A long description: the pill's place above the tabs is far below the title.
    long_text = "Text before the edit\n\n" + "Line\n\n" * 40
    issue = create_issue(api_client, live_project["key"], "Title before the edit", description=long_text)
    _open(page, issue["key"])

    _patch(api_client, issue["key"], subject="Title after the edit", description="Text after the edit")

    pill = page.locator(PILL)
    expect(pill).to_be_visible(timeout=5000)
    expect(pill).to_have_text("This issue was changed. Show the latest version")
    # Read at the top of the page, the notice is in view.
    assert page.evaluate("window.scrollY") == 0
    box = pill.bounding_box()
    assert box is not None and 0 <= box["y"] and box["y"] + box["height"] <= 700, box
    page.wait_for_timeout(500)  # a second notice, if one came, would show up by now
    assert _visible_notices(page) == 1
    expect(page.locator(LIVE_REGION)).to_contain_text("This issue was changed by someone else.", timeout=5000)
    expect(page.locator("h1.issue-title")).to_have_text("Title before the edit")

    with page.expect_navigation():
        pill.click()
    expect(page.locator("h1.issue-title")).to_have_text("Title after the edit")
    expect(page.locator(".description-card").first).to_contain_text("Text after the edit")
    expect(page.locator(".description-card").first).not_to_contain_text("Text before the edit")
    expect(page.locator("#issue-activity")).to_contain_text("Title after the edit")
    assert _visible_notices(page) == 0
    # The reader asked for the latest version: the focus is on its title, and the page says so.
    expect(page.locator("h1.issue-title")).to_be_focused()
    expect(page.locator(LIVE_REGION)).to_have_text("Showing the latest version of this issue.", timeout=5000)


def test_own_changes_in_another_tab_show_nothing(auth_page: Page, api_client: httpx.Client, live_project: dict) -> None:
    page = auth_page
    issue = create_issue(api_client, live_project["key"], "Issue B comments on")
    _open(page, issue["key"])
    other = page.context.new_page()
    _open(other, issue["key"])

    _comment_in_browser(other, "My own comment from another tab")
    _open(other, issue["key"])
    page.wait_for_timeout(1500)
    expect(page.locator(PILL)).to_be_hidden()

    # The channel works: someone else's comment does show, counted once.
    _comment(api_client, issue["key"], "Someone else's comment")
    expect(page.locator(PILL)).to_have_text("1 new update. Show", timeout=5000)
    expect(other.locator(PILL)).to_have_text("1 new update. Show", timeout=5000)
    other.close()


def test_a_reply_being_written_is_not_replaced_without_asking(
    auth_page: Page, api_client: httpx.Client, live_project: dict
) -> None:
    page = auth_page
    issue = create_issue(api_client, live_project["key"], "Issue with a reply in progress")
    first = _comment(api_client, issue["key"], "A comment to reply to")
    _open(page, issue["key"])

    entry = page.locator(f"#journal-{first['id']}")
    entry.get_by_text("↩ Reply").click()
    entry.locator("textarea").fill("A reply in progress")

    _comment(api_client, issue["key"], "A comment while B replies")
    pill = page.locator(PILL)
    expect(pill).to_be_visible(timeout=5000)
    page.wait_for_timeout(1000)
    # Never reloaded by itself.
    expect(entry.locator("textarea")).to_have_value("A reply in progress")

    messages: list[str] = []

    def decline(dialog) -> None:  # type: ignore[no-untyped-def]
        messages.append(dialog.message)
        dialog.dismiss()

    page.once("dialog", decline)
    pill.click()
    page.wait_for_timeout(500)
    assert messages == ["You have an unsaved reply or comment edit. Load the new updates anyway and lose it?"]
    expect(entry.locator("textarea")).to_have_value("A reply in progress")
    expect(pill).to_be_visible()
    expect(page.locator("#issue-activity")).not_to_contain_text("A comment while B replies")

    page.once("dialog", lambda dialog: dialog.accept())
    pill.click()
    expect(page.locator("#issue-activity")).to_contain_text("A comment while B replies", timeout=5000)
    expect(pill).to_be_hidden()


def _publish_private_note(issue: dict, author_id: int) -> None:
    """Store a private note by *author_id* and publish its event as the services would.

    No writer in the product creates a private note (they arrive by import,
    which publishes nothing), so the test stores one and publishes the
    ``issue.commented`` event the domain events module builds for it.
    """
    from specivo.realtime.events import Audience, LiveEvent, issue_topic
    from specivo.realtime.publisher import CHANNEL, encode

    url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    redis_url = os.environ["REDIS_URL"]

    async def _go() -> None:
        import redis.asyncio as aioredis

        conn = await asyncpg.connect(url)
        try:
            row = await conn.fetchrow(
                "SELECT project_id, author_id, assigned_to_id FROM issues WHERE id = $1", issue["id"]
            )
            journal_id = await conn.fetchval(
                "INSERT INTO journals (issue_id, project_id, user_id, notes, is_private, sequence, created_at) "
                "VALUES ($1, $2, $3, 'A private note', true, "
                "(SELECT coalesce(max(sequence), 0) + 1 FROM journals WHERE issue_id = $1), now()) RETURNING id",
                issue["id"],
                row["project_id"],
                author_id,
            )
        finally:
            await conn.close()
        event = LiveEvent(
            "issue.commented",
            topics=(issue_topic(issue["id"]),),
            payload={
                "issue_id": issue["id"],
                "issue_ref": issue["key"],
                "journal_id": journal_id,
                "actor_id": author_id,
            },
            audience=Audience(
                project_id=row["project_id"],
                user_ids=(row["author_id"], row["assigned_to_id"]),
                private_note=True,
                note_author_id=author_id,
            ),
        )
        client = aioredis.from_url(redis_url)
        try:
            await client.publish(CHANNEL, encode(event))
        finally:
            await client.aclose()

    _run(_go)


def test_a_private_note_reaches_only_readers_of_private_notes(
    auth_page: Page, admin_page: Page, api_client: httpx.Client, live_project: dict
) -> None:
    issue = create_issue(api_client, live_project["key"], "Issue with a private note")
    # The note's author is a third user, so neither reader skips it as their own.
    login = f"livenote-{unique_key().lower()}"
    resp = api_client.post(
        "/api/v1/admin/users/", json={"login": login, "email": f"{login}@example.com", "display_name": "Note author"}
    )
    assert resp.status_code == 201, resp.text
    author_id = int(resp.json()["id"])
    _open(auth_page, issue["key"])
    _open(admin_page, issue["key"])

    _publish_private_note(issue, author_id)

    # The admin reads private notes: the pill shows. B may not: nothing.
    expect(admin_page.locator(PILL)).to_have_text("1 new update. Show", timeout=5000)
    auth_page.wait_for_timeout(1000)
    expect(auth_page.locator(PILL)).to_be_hidden()

    # B's subscription still works for what B may read.
    _comment(api_client, issue["key"], "A public comment")
    expect(auth_page.locator(PILL)).to_have_text("1 new update. Show", timeout=5000)


def test_a_deleted_issue_says_it_is_no_longer_available(
    auth_page: Page, api_client: httpx.Client, live_project: dict
) -> None:
    page = auth_page
    issue = create_issue(api_client, live_project["key"], "Issue that goes away")
    _open(page, issue["key"])

    resp = api_client.delete(f"/api/v1/issues/{issue['key']}/")
    assert resp.status_code in (200, 204), resp.text

    gone = page.locator(GONE)
    expect(gone).to_be_visible(timeout=5000)
    expect(gone).to_contain_text("This issue is no longer available here.")
    link = gone.get_by_role("link", name="Go to the project")
    expect(link).to_have_attribute("href", f"/projects/{live_project['key']}/")
    expect(page.locator(PILL)).to_be_hidden()


def test_with_the_socket_blocked_the_page_works_as_before(
    auth_page: Page, api_client: httpx.Client, live_project: dict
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
    page.route_web_socket("**/ws/", lambda ws: pending.append(ws))
    issue = create_issue(api_client, live_project["key"], "Issue without a socket")

    page.goto(f"/issue/{issue['key']}/")
    for _ in range(150):
        while pending:
            pending.pop().close(code=1011, reason="blocked by the test")
        if page.locator("html").get_attribute("data-sp-realtime") == "fallback":
            break
        page.wait_for_timeout(100)
    expect(page.locator("html")).to_have_attribute("data-sp-realtime", "fallback")

    _comment(api_client, issue["key"], "A comment nobody announces")
    _patch(api_client, issue["key"], status_id=_status_id("In Progress"))
    page.wait_for_timeout(1500)
    expect(page.locator(PILL)).to_be_hidden()
    expect(page.locator(GONE)).to_be_hidden()
    # The page still works: a comment of B's own is saved as before.
    _comment_in_browser(page, "Posted without live updates")
    expect(page.locator("#issue-activity")).to_contain_text("Posted without live updates")
    assert not [e for e in errors if "WebSocket" not in e], errors


def test_the_pill_fits_a_phone(auth_page: Page, api_client: httpx.Client, live_project: dict) -> None:
    page = auth_page
    page.set_viewport_size({"width": 390, "height": 844})
    issue = create_issue(api_client, live_project["key"], "An issue with a rather long subject on a narrow screen")
    _open(page, issue["key"])

    _patch(api_client, issue["key"], status_id=_status_id("In Progress"))
    pill = page.locator(PILL)
    expect(pill).to_be_visible(timeout=5000)
    expect(pill).to_have_text(CHANGED_TEXT)
    box = pill.bounding_box()
    assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390, box
    assert page.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 0


def test_the_pill_shows_on_another_tab_and_opens_the_activity(
    auth_page: Page, api_client: httpx.Client, live_project: dict
) -> None:
    page = auth_page
    issue = create_issue(api_client, live_project["key"], "Issue read on the Relations tab")
    _open(page, issue["key"])
    page.locator("a.activity-tab[data-tab='relations']").click()
    expect(page.locator("#issue-activity")).to_be_hidden()

    _comment(api_client, issue["key"], "A comment while B looks at relations")
    pill = page.locator(PILL)
    expect(pill).to_be_visible(timeout=5000)
    pill.click()
    expect(page.locator("a.activity-tab[data-tab='activity']")).to_have_class(re.compile(r"\bactive\b"))
    expect(page.locator("#issue-activity")).to_contain_text("A comment while B looks at relations", timeout=5000)


def test_an_editor_opened_but_untouched_is_not_unsaved_input(
    auth_page: Page, api_client: httpx.Client, live_project: dict
) -> None:
    page = auth_page
    issue = create_issue(api_client, live_project["key"], "Issue with an open editor", description="Some text")
    _open(page, issue["key"])
    page.get_by_role("button", name="Edit", exact=True).first.click()
    expect(page.locator(".EasyMDEContainer")).to_be_visible()

    _patch(api_client, issue["key"], status_id=_status_id("In Progress"))
    pill = page.locator(PILL)
    expect(pill).to_have_text(CHANGED_TEXT, timeout=5000)
    dialogs: list[str] = []
    page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.dismiss()))
    with page.expect_navigation():
        pill.click()
    assert dialogs == []


# -- after a reconnect: the page asks once what changed while it was away ----

# The tab's visibility is under the test's control, and the connection is let
# go after 200 ms hidden instead of 5 minutes (``hiddenCloseMs``).
_HIDEABLE = """
window.spRealtimeOptions = {hiddenCloseMs: 200};
window.__spHidden = false;
Object.defineProperty(document, 'visibilityState', {
    configurable: true, get: function () { return window.__spHidden ? 'hidden' : 'visible'; }
});
Object.defineProperty(document, 'hidden', {configurable: true, get: function () { return window.__spHidden; }});
// What a server "resync" does: every resync handler with the topic (or null).
window.__spResync = [];
document.addEventListener('alpine:init', function () {
    var onResync = spRealtime.onResync;
    spRealtime.onResync = function (handler) {
        window.__spResync.push(handler);
        return onResync(handler);
    };
});
"""
_FIRE_RESYNC = "topic => window.__spResync.forEach(function (fn) { fn({topic: topic}); })"
_SET_HIDDEN = "hidden => { window.__spHidden = hidden; document.dispatchEvent(new Event('visibilitychange')); }"
LIVE_STATE = "/live-state/"


def _hide(page: Page) -> None:
    """Hide the tab until the client lets the connection go, as after 5 minutes away."""
    page.evaluate(_SET_HIDDEN, True)
    expect(page.locator("html")).to_have_attribute("data-sp-realtime", "connecting", timeout=5000)


def _show(page: Page, key: str, checks: list[str]) -> None:
    """Show the tab again and wait for the reconnect and the one check that follows it."""
    with page.expect_response(lambda r: LIVE_STATE in r.url, timeout=10000):
        page.evaluate(_SET_HIDDEN, False)
        _open_again(page, key)
    page.wait_for_timeout(1000)  # a second check, if one were made, would show up by now
    assert len(checks) == 1, checks


def _open_again(page: Page, key: str) -> None:
    expect(page.locator("html")).to_have_attribute("data-sp-realtime", "online", timeout=15000)
    page.wait_for_function("t => window.spRealtime.isSubscribed(t)", arg=f"issue:{key}", timeout=15000)


def _hideable(page: Page) -> list[str]:
    page.add_init_script(_HIDEABLE)
    checks: list[str] = []
    page.on("request", lambda r: checks.append(r.url) if LIVE_STATE in r.url else None)
    return checks


def test_hidden_then_shown_with_nothing_changed_shows_no_pill(
    auth_page: Page, api_client: httpx.Client, live_project: dict
) -> None:
    page = auth_page
    checks = _hideable(page)
    issue = create_issue(api_client, live_project["key"], "Issue nobody touches")
    _comment(api_client, issue["key"], "A comment from before the page was opened")
    _open(page, issue["key"])
    # B's own comment while away is not news either.
    own = page.context.new_page()
    _open(own, issue["key"])

    _hide(page)
    _comment_in_browser(own, "My own comment while the first tab is hidden")
    own.close()
    _show(page, issue["key"], checks)

    expect(page.locator(PILL)).to_be_hidden()
    assert "since=" in checks[0] and "lock_version=" in checks[0]


def test_a_comment_while_away_shows_the_counted_pill(
    auth_page: Page, api_client: httpx.Client, live_project: dict
) -> None:
    page = auth_page
    checks = _hideable(page)
    issue = create_issue(api_client, live_project["key"], "Issue commented on while hidden")
    _open(page, issue["key"])

    _hide(page)
    _comment(api_client, issue["key"], "A comment B did not see arrive")
    _comment(api_client, issue["key"], "And another one")
    _show(page, issue["key"], checks)

    pill = page.locator(PILL)
    expect(pill).to_have_text("2 new updates. Show", timeout=5000)
    pill.click()
    expect(page.locator("#issue-activity")).to_contain_text("And another one", timeout=5000)
    expect(pill).to_be_hidden()

    # The activity now shows them: the next reconnect finds nothing new.
    checks.clear()
    _hide(page)
    _show(page, issue["key"], checks)
    expect(pill).to_be_hidden()


def test_a_text_edit_while_away_offers_the_full_reload(
    auth_page: Page, api_client: httpx.Client, live_project: dict
) -> None:
    page = auth_page
    checks = _hideable(page)
    issue = create_issue(api_client, live_project["key"], "Title before going away", description="Old text")
    _open(page, issue["key"])

    _hide(page)
    _patch(api_client, issue["key"], subject="Title changed while away", description="New text")
    _show(page, issue["key"], checks)

    pill = page.locator(PILL)
    expect(pill).to_have_text(CHANGED_TEXT, timeout=5000)
    assert _visible_notices(page) == 1
    with page.expect_navigation():
        pill.click()
    expect(page.locator("h1.issue-title")).to_have_text("Title changed while away")
    expect(page.locator(".description-card").first).to_contain_text("New text")


def test_when_the_check_fails_the_pill_says_there_may_be_updates(
    auth_page: Page, api_client: httpx.Client, live_project: dict
) -> None:
    page = auth_page
    checks = _hideable(page)
    page.route("**/live-state/**", lambda route: route.fulfill(status=503, body="unavailable"))
    issue = create_issue(api_client, live_project["key"], "Issue whose check fails")
    _open(page, issue["key"])

    _hide(page)
    _show(page, issue["key"], checks)

    expect(page.locator(PILL)).to_have_text("There may be new updates. Show", timeout=5000)


def test_an_uncertain_pill_goes_away_when_the_check_keeps_failing(
    auth_page: Page, api_client: httpx.Client, live_project: dict
) -> None:
    """Show loads the activity; a second failed check has nothing new to say, so the pill does not return."""
    page = auth_page
    checks = _hideable(page)
    page.route("**/live-state/**", lambda route: route.fulfill(status=503, body="unavailable"))
    issue = create_issue(api_client, live_project["key"], "Issue whose check keeps failing")
    _open(page, issue["key"])

    _hide(page)
    _show(page, issue["key"], checks)
    pill = page.locator(PILL)
    expect(pill).to_have_text("There may be new updates. Show", timeout=5000)

    with page.expect_response(lambda r: LIVE_STATE in r.url, timeout=10000):
        pill.click()
    page.wait_for_timeout(1000)
    expect(pill).to_be_hidden()


def test_an_uncertain_pill_checks_again_and_finds_a_field_change(
    auth_page: Page, api_client: httpx.Client, live_project: dict
) -> None:
    """The check failed, so the pill could only load the activity; the check after that sees the edit."""
    page = auth_page
    checks = _hideable(page)
    failed: list[str] = []

    def fail_once(route) -> None:  # type: ignore[no-untyped-def]
        if failed:
            route.continue_()
            return
        failed.append(route.request.url)
        route.fulfill(status=503, body="unavailable")

    page.route("**/live-state/**", fail_once)
    issue = create_issue(api_client, live_project["key"], "Title before the failed check")
    _open(page, issue["key"])

    _hide(page)
    _patch(api_client, issue["key"], subject="Title the failed check missed")
    _show(page, issue["key"], checks)
    pill = page.locator(PILL)
    expect(pill).to_have_text("There may be new updates. Show", timeout=5000)

    with page.expect_response(lambda r: LIVE_STATE in r.url and r.status == 200, timeout=10000):
        pill.click()
    expect(page.locator("#issue-activity")).to_contain_text("Title the failed check missed", timeout=5000)
    expect(pill).to_have_text(CHANGED_TEXT, timeout=5000)
    assert _visible_notices(page) == 1


def test_resyncs_close_together_make_one_check(auth_page: Page, api_client: httpx.Client, live_project: dict) -> None:
    """A server resync for the topic runs the same check; several in a row ask once."""
    page = auth_page
    checks = _hideable(page)
    issue = create_issue(api_client, live_project["key"], "Issue resynced twice")
    _open(page, issue["key"])

    with page.expect_response(lambda r: LIVE_STATE in r.url, timeout=10000):
        page.evaluate(_FIRE_RESYNC, f"issue:{issue['key']}")
        page.evaluate(_FIRE_RESYNC, None)
        page.evaluate(_FIRE_RESYNC, "issue:OTHER-1")  # another topic: not this page's business
    page.wait_for_timeout(1500)
    assert len(checks) == 1, checks
    expect(page.locator(PILL)).to_be_hidden()


def test_an_answer_overtaken_by_show_does_not_count_again(
    auth_page: Page, api_client: httpx.Client, live_project: dict
) -> None:
    """Show reloads the activity while a check is under way: its answer is dropped and asked again."""
    page = auth_page
    checks = _hideable(page)
    held: list = []
    page.route("**/live-state/**", lambda route: held.append(route) if not held else route.continue_())
    issue = create_issue(api_client, live_project["key"], "Issue shown during a check")
    _open(page, issue["key"])
    _comment(api_client, issue["key"], "A comment that arrives live")
    pill = page.locator(PILL)
    expect(pill).to_have_text("1 new update. Show", timeout=5000)

    page.evaluate(_FIRE_RESYNC, None)
    for _ in range(50):
        if held:
            break
        page.wait_for_timeout(100)
    assert held, "the check was not made"
    pill.click()
    expect(page.locator("#issue-activity")).to_contain_text("A comment that arrives live", timeout=5000)
    expect(pill).to_be_hidden()

    with page.expect_response(lambda r: LIVE_STATE in r.url and r.request != held[0].request, timeout=10000):
        held[0].continue_()
    page.wait_for_timeout(1000)
    expect(pill).to_be_hidden()
    assert len(checks) == 2, checks
