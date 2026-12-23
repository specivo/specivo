"""The notifications page (/my/notifications/) against a real server.

The admin (``api_client``) acts on issues; ``e2e_user`` reads the page in
the browser (``auth_page``, and a second window of their own):

- each kind has its own marker and label; the kind chips filter, and the
  filter is in the URL;
- "Mark all read" changes only the current filter;
- "Done" moves an item to the Done tab and "Move to inbox" brings it back;
  bulk "Done" and "Mark read" on the selected items;
- a new notification shows the pill instead of moving the list, and the
  pill loads it; a change made in another window updates the row in place;
- "Load more" appends the next page into the same day;
- "Unwatch" stops watching the issue;
- the item controls work from the keyboard and focus follows them;
- without JavaScript the filters still work and the action controls are hidden;
- the page fits at 1440 px and 390 px.

Set ``SP_SHOT`` to a path prefix to save screenshots of the layout test.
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
from playwright.sync_api import BrowserContext, Locator, Page, expect

from specivo.testing.e2e_base import create_issue, create_project

pytestmark = [pytest.mark.e2e]

USER_LOGIN = "e2e_user"
PAGE = "/my/notifications/"
_UNREAD = re.compile(r"\bsp-notif-unread\b")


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
def user_api(e2e_server: str, _user_auth: tuple[str, list[dict]]) -> Generator[httpx.Client]:
    """The reading user's own API client; every test starts with an empty inbox (all done)."""
    token, _ = _user_auth
    client = httpx.Client(base_url=e2e_server, timeout=10, headers={"Authorization": f"Bearer {token}"})
    resp = client.post("/api/v1/notifications/bulk/", json={"action": "done", "filter": {"state": "inbox"}})
    assert resp.status_code == 200, resp.text
    yield client
    client.close()


@pytest.fixture
def project(api_client: httpx.Client) -> dict:
    """A project the reading user is a member of, so mentions, assignments and watching reach them."""
    created = create_project(api_client, prefix="INBX")
    role_id = _db_value(
        "INSERT INTO roles (name, permissions) VALUES ($1, '[\"view_issues\"]'::jsonb) RETURNING id",
        f"Inbox {created['key']}",
    )
    user_id = _db_value("SELECT id FROM users WHERE lower(login) = $1", USER_LOGIN)
    resp = api_client.post(
        f"/api/v1/projects/{created['key']}/members/", json={"user_id": user_id, "role_ids": [role_id]}
    )
    assert resp.status_code in (200, 201), resp.text
    created["user_id"] = user_id
    return created


# -- acting as the admin -------------------------------------------------------


def _mention(api: httpx.Client, project_key: str, subject: str) -> dict:
    issue = create_issue(api, project_key, subject)
    resp = api.post(f"/api/v1/issues/{issue['key']}/journals/", json={"notes": f"Could you check this, @{USER_LOGIN}?"})
    assert resp.status_code == 201, resp.text
    return issue


def _watched(api: httpx.Client, user_api: httpx.Client, project_key: str, subject: str) -> dict:
    issue = create_issue(api, project_key, subject)
    resp = user_api.post(f"/api/v1/issues/{issue['key']}/watchers/")
    assert resp.status_code == 201, resp.text
    return issue


def _comment(api: httpx.Client, user_api: httpx.Client, project_key: str, subject: str, notes: str) -> dict:
    """A comment on an issue the reading user watches."""
    issue = _watched(api, user_api, project_key, subject)
    resp = api.post(f"/api/v1/issues/{issue['key']}/journals/", json={"notes": notes})
    assert resp.status_code == 201, resp.text
    return issue


def _update(api: httpx.Client, key: str, **fields: object) -> None:
    current = api.get(f"/api/v1/issues/{key}/")
    assert current.status_code == 200, current.text
    resp = api.patch(f"/api/v1/issues/{key}/", json={**fields, "lock_version": current.json()["lock_version"]})
    assert resp.status_code == 200, resp.text


def _other_id(table: str, column: str, issue_key: str) -> int:
    """Another row of *table* than the issue's *column* (a status or priority to change to)."""
    project_key, number = issue_key.rsplit("-", 1)
    value = _db_value(
        f"SELECT t.id FROM {table} t, issues i WHERE i.project_key = $1 AND i.sequence_number = $2 "
        f"AND t.id <> i.{column} ORDER BY t.id LIMIT 1",
        project_key,
        int(number),
    )
    assert isinstance(value, int)
    return value


def _seed_mix(api: httpx.Client, user_api: httpx.Client, project: dict) -> dict[str, dict]:
    """One notification of every kind: some unread, some read, one done (hidden from the inbox)."""
    key = project["key"]
    made: dict[str, dict] = {}
    made["done"] = _comment(api, user_api, key, "Archive the old release notes", "Archived, nothing else to do here.")
    status_issue = _watched(api, user_api, key, "Payment webhook retries forever")
    _update(api, status_issue["key"], status_id=_other_id("issue_statuses", "status_id", status_issue["key"]))
    made["status"] = status_issue
    change_issue = _watched(api, user_api, key, "Dashboard loads slowly for large projects")
    _update(api, change_issue["key"], priority_id=_other_id("issue_priorities", "priority_id", change_issue["key"]))
    made["change"] = change_issue
    assigned = create_issue(api, key, "Upgrade the search index to the new schema")
    _update(api, assigned["key"], assigned_to_id=project["user_id"])
    made["assignment"] = assigned
    made["comment"] = _comment(
        api,
        user_api,
        key,
        "Login redirect loops when the session cookie is missing",
        "The redirect loops when the session cookie is missing. I traced it to the middleware that refreshes "
        "the token before the session is restored, so every request bounces back to the login page.",
    )
    made["mention"] = _mention(api, key, "Export to CSV drops the last row")

    items = user_api.get("/api/v1/notifications/", params={"limit": 50}).json()["items"]
    by_ref = {i["subject"]["ref"]: i for i in items if i["subject"]}
    done = by_ref[made["done"]["key"]]["id"]
    assert user_api.patch(f"/api/v1/notifications/{done}/", json={"done": True}).status_code == 200
    for name in ("status", "change"):
        row = by_ref[made[name]["key"]]["id"]
        assert user_api.patch(f"/api/v1/notifications/{row}/", json={"read": True}).status_code == 200
    return made


# -- reading -----------------------------------------------------------------------


def _items(page: Page) -> Locator:
    return page.locator(".sp-notif-feed .sp-notif-item")


def _item(page: Page, subject: str) -> Locator:
    return _items(page).filter(has=page.locator(".sp-notif-subject", has_text=subject))


def _open(page: Page, query: str = "") -> None:
    page.goto(PAGE + query)
    expect(page.locator(".sp-notif-inbox.sp-notif-inbox-live")).to_be_attached()


def _bulk_request(page: Page):  # type: ignore[no-untyped-def]
    """Wait for the page's next bulk state change to be answered."""
    return page.expect_response(lambda r: r.url.endswith("/api/v1/notifications/bulk/") and r.request.method == "POST")


def _expect_online(page: Page) -> None:
    expect(page.locator("html")).to_have_attribute("data-sp-realtime", "online", timeout=15000)


def test_kinds_are_told_apart_and_the_chips_filter(
    auth_page: Page, api_client: httpx.Client, user_api: httpx.Client, project: dict
) -> None:
    made = _seed_mix(api_client, user_api, project)
    page = auth_page
    page.set_viewport_size({"width": 1440, "height": 900})
    _open(page)

    expected = {
        "mention": ("Mention", True),
        "assignment": ("Assignment", True),
        "comment": ("Comment", False),
        "status": ("Status change", False),
        "change": ("Issue change", False),
    }
    for name, (label, direct) in expected.items():
        item = _item(page, made[name]["subject"])
        expect(item).to_have_count(1)
        marker = item.locator(".sp-notif-kind")
        expect(marker.locator(".sp-notif-kind-label")).to_have_text(label)
        expect(marker.locator(".sp-notif-kind-label")).to_be_visible()
        expect(marker.locator("svg")).to_be_visible()
        if direct:
            expect(item).to_have_class(re.compile(r"\bsp-notif-direct\b"))
    expect(_item(page, made["done"]["subject"])).to_have_count(0)  # done: not in the inbox
    expect(_item(page, made["status"]["subject"])).not_to_have_class(_UNREAD)
    expect(_item(page, made["comment"]["subject"])).to_have_class(_UNREAD)
    expect(_item(page, made["status"]["subject"]).locator(".sp-notif-changes .badge-status")).to_have_count(2)
    expect(_item(page, made["comment"]["subject"]).locator(".sp-notif-excerpt")).to_contain_text("redirect loops")

    mentions = page.locator("[data-notif-chip='mention']")
    expect(mentions.locator(".sp-notif-chip-count")).to_contain_text("1")
    mentions.click()
    page.wait_for_url(re.compile(r"kind=mention"))
    expect(page.locator("[data-notif-chip='mention']")).to_have_attribute("aria-current", "true")
    expect(_items(page)).to_have_count(1)
    expect(_items(page).first).to_have_attribute("data-notif-kind", "mention")

    # A second chip adds its kind; "All kinds" clears them.
    page.locator("[data-notif-chip='comment']").click()
    page.wait_for_url(re.compile(r"kind=mention&kind=comment"))
    expect(_items(page)).to_have_count(2)
    page.locator(".sp-notif-chip-clear").click()
    page.wait_for_url(re.compile(r"/my/notifications/$"))
    expect(_items(page)).to_have_count(5)


def test_mark_all_read_changes_only_the_current_filter(
    auth_page: Page, api_client: httpx.Client, user_api: httpx.Client, project: dict
) -> None:
    _mention(api_client, project["key"], "Mark all mention")
    _comment(api_client, user_api, project["key"], "Mark all comment", "A comment that stays unread.")
    page = auth_page
    _open(page, "?kind=mention")
    expect(_items(page)).to_have_count(1)
    expect(_items(page).first).to_have_class(_UNREAD)

    page.locator(".sp-notif-inbox-mark-all").click()
    expect(_items(page).first).not_to_have_class(_UNREAD)
    expect(page.locator("[data-notif-chip='mention'] .sp-notif-chip-count")).to_be_hidden()
    counts = user_api.get("/api/v1/notifications/counts/").json()
    assert counts["by_kind"]["mention"] == 0 and counts["by_kind"]["comment"] == 1


def test_done_moves_an_item_to_the_done_tab_and_back(
    auth_page: Page, api_client: httpx.Client, user_api: httpx.Client, project: dict
) -> None:
    # Subjects carry the project key: the Done tab also lists earlier runs' rows.
    older, newer = f"Done older {project['key']}", f"Done newer {project['key']}"
    _comment(api_client, user_api, project["key"], older, "First.")
    _comment(api_client, user_api, project["key"], newer, "Second.")
    page = auth_page
    _open(page)
    expect(_items(page)).to_have_count(2)

    _item(page, newer).locator("[data-notif-action='done']").click()
    expect(_item(page, newer)).to_have_count(0)
    expect(_item(page, older).locator(".sp-notif-link")).to_be_focused()
    expect(page.locator(".sp-notif-inbox [aria-live='polite']")).to_have_text("Marked done.")

    page.locator("[data-notif-tab='done']").click()
    page.wait_for_url(re.compile(r"state=done"))
    done = _item(page, newer)
    expect(done).to_have_count(1)
    expect(done.locator("[data-notif-action='undone']")).to_be_visible()
    expect(done.locator("[data-notif-action='done']")).to_be_hidden()
    done.locator("[data-notif-action='undone']").click()
    expect(_item(page, newer)).to_have_count(0)

    page.locator("[data-notif-tab='inbox']").click()
    expect(_item(page, newer)).to_have_count(1)


def test_bulk_done_and_mark_read_on_the_selection(
    auth_page: Page, api_client: httpx.Client, user_api: httpx.Client, project: dict
) -> None:
    # Subjects carry the project key: the Done tab also lists earlier runs' rows.
    for n in range(3):
        _comment(api_client, user_api, project["key"], f"Bulk item {n} {project['key']}", f"Comment {n}.")
    page = auth_page
    _open(page)
    expect(_items(page)).to_have_count(3)
    toolbar = page.locator(".sp-notif-bulk-actions")
    expect(toolbar).to_be_hidden()

    _item(page, f"Bulk item 0 {project['key']}").locator(".sp-notif-select").check()
    _item(page, f"Bulk item 1 {project['key']}").locator(".sp-notif-select").check()
    expect(toolbar).to_be_visible()
    expect(page.locator(".sp-notif-selected")).to_have_text("2 selected")
    with _bulk_request(page) as done:
        toolbar.locator("[data-notif-bulk='done']").click()
    assert done.value.ok, done.value.status
    expect(_items(page)).to_have_count(1)
    expect(toolbar).to_be_hidden()
    expect(page.locator(".sp-notif-select-all input")).to_be_focused()

    page.locator(".sp-notif-select-all input").check()
    expect(page.locator(".sp-notif-selected")).to_have_text("1 selected")
    # The row loses its unread class at once (optimistic); the server's count
    # is only final once the bulk request has answered.
    with _bulk_request(page) as read:
        toolbar.locator("[data-notif-bulk='read']").click()
    assert read.value.ok, read.value.status
    expect(_items(page).first).not_to_have_class(_UNREAD)
    assert user_api.get("/api/v1/notifications/counts/").json()["total"] == 0

    page.locator("[data-notif-tab='done']").click()
    expect(_item(page, f"Bulk item 0 {project['key']}")).to_have_count(1)
    expect(_item(page, f"Bulk item 1 {project['key']}")).to_have_count(1)


def test_a_new_notification_shows_the_pill_and_another_window_updates_rows_in_place(
    auth_context: BrowserContext,
    browser,
    e2e_server: str,
    _user_auth: tuple[str, list[dict]],
    api_client: httpx.Client,
    user_api: httpx.Client,
    project: dict,
) -> None:
    _comment(api_client, user_api, project["key"], "Live older comment", "Already here.")
    page = auth_context.new_page()
    _open(page)
    _expect_online(page)
    expect(_items(page)).to_have_count(1)
    page.mouse.move(5, 5)

    _mention(api_client, project["key"], "Live new mention")
    pill = page.locator(".sp-notif-new-pill")
    expect(pill).to_have_text("1 new notification, show", timeout=5000)
    # The list did not move: the new item is not in it yet.
    expect(_items(page)).to_have_count(1)
    expect(_items(page).first.locator(".sp-notif-subject")).to_contain_text("Live older comment")

    pill.click()
    expect(pill).to_be_hidden()
    expect(_items(page)).to_have_count(2)
    expect(_items(page).first.locator(".sp-notif-subject")).to_contain_text("Live new mention")
    expect(_items(page).first.locator(".sp-notif-link")).to_be_focused()
    page.mouse.move(5, 5)
    page.locator("h1").click()  # focus and pointer leave the list

    # The same user in another window: what they do there shows here without moving rows.
    other_context = browser.new_context(base_url=e2e_server)
    other_context.add_cookies(_user_auth[1])
    try:
        other = other_context.new_page()
        _open(other)
        _item(other, "Live new mention").locator("[data-notif-action='read']").click()
        expect(_item(other, "Live new mention")).not_to_have_class(_UNREAD)
        expect(_item(page, "Live new mention")).not_to_have_class(_UNREAD, timeout=5000)

        _item(other, "Live older comment").locator("[data-notif-action='done']").click()
        expect(_item(other, "Live older comment")).to_have_count(0)
        expect(_item(page, "Live older comment")).to_have_class(re.compile(r"\bsp-notif-stale\b"), timeout=5000)
        # Faded and named in words, not by opacity.
        expect(_item(page, "Live older comment").get_by_test_id("notif-stale-label")).to_be_visible()
        expect(_item(page, "Live older comment")).to_have_css("opacity", "1")
        expect(_item(page, "Live new mention").get_by_test_id("notif-stale-label")).to_be_hidden()
        expect(page.locator("[aria-live='polite'][x-text='announcement']")).to_have_text(
            "1 notification no longer in this view", timeout=5000
        )
        expect(_items(page)).to_have_count(2)
    finally:
        other_context.close()


def test_load_more_appends_into_the_same_day(
    auth_page: Page, api_client: httpx.Client, user_api: httpx.Client, project: dict
) -> None:
    for n in range(3):
        _comment(api_client, user_api, project["key"], f"Paged item {n}", f"Comment {n}.")
    page = auth_page
    _open(page, "?per_page=2")
    expect(_items(page)).to_have_count(2)
    expect(page.locator(".sp-notif-day")).to_have_count(1)

    page.locator(".sp-notif-load-more").click()
    expect(_items(page)).to_have_count(3)
    expect(page.locator(".sp-notif-day")).to_have_count(1)
    expect(page.locator(".sp-notif-day-heading")).to_have_text("Today")
    expect(page.locator(".sp-notif-load-more")).to_have_count(0)
    expect(_item(page, "Paged item 0").locator(".sp-notif-link")).to_be_focused()


def test_unwatch_stops_watching_the_issue(
    auth_page: Page, api_client: httpx.Client, user_api: httpx.Client, project: dict
) -> None:
    issue = _comment(api_client, user_api, project["key"], "Unwatch me", "Noise.")
    page = auth_page
    _open(page)
    item = _item(page, "Unwatch me")
    item.locator("[data-notif-action='unwatch']").click()
    expect(item.locator("[data-notif-action='unwatch']")).to_have_count(0)
    expect(page.locator(".sp-notif-inbox [aria-live='polite']")).to_have_text(f"You no longer watch {issue['key']}.")
    watchers = api_client.get(f"/api/v1/issues/{issue['key']}/watchers/").json()
    assert all(w["login"] != USER_LOGIN for w in watchers)


def test_the_item_controls_work_from_the_keyboard(
    auth_page: Page, api_client: httpx.Client, user_api: httpx.Client, project: dict
) -> None:
    _comment(api_client, user_api, project["key"], "Keys older", "First.")
    _comment(api_client, user_api, project["key"], "Keys newer", "Second.")
    page = auth_page
    _open(page)
    first = _item(page, "Keys newer")

    first.locator(".sp-notif-select").focus()
    page.keyboard.press("Tab")
    expect(first.locator(".sp-notif-link")).to_be_focused()
    page.keyboard.press("Tab")
    expect(first.locator("[data-notif-action='read']")).to_be_focused()
    page.keyboard.press("Enter")
    expect(first).not_to_have_class(_UNREAD)
    expect(first.locator("[data-notif-action='unread']")).to_be_focused()
    page.keyboard.press("Enter")
    expect(first).to_have_class(_UNREAD)
    expect(first.locator("[data-notif-action='read']")).to_be_focused()

    page.keyboard.press("Tab")
    expect(first.locator("[data-notif-action='done']")).to_be_focused()
    page.keyboard.press("Enter")
    expect(_item(page, "Keys newer")).to_have_count(0)
    expect(_item(page, "Keys older").locator(".sp-notif-link")).to_be_focused()


def test_without_javascript_the_filters_work_and_actions_are_hidden(
    browser,
    e2e_server: str,
    _user_auth: tuple[str, list[dict]],
    api_client: httpx.Client,
    user_api: httpx.Client,
    project: dict,
) -> None:
    _mention(api_client, project["key"], "No script mention")
    _comment(api_client, user_api, project["key"], "No script comment", "Plain.")
    context = browser.new_context(base_url=e2e_server, java_script_enabled=False)
    context.add_cookies(_user_auth[1])
    try:
        page = context.new_page()
        page.goto(PAGE)
        expect(_items(page)).to_have_count(2)
        expect(page.locator(".sp-notif-select").first).to_be_hidden()
        expect(page.locator(".sp-notif-item .sp-notif-actions").first).to_be_hidden()
        expect(page.locator(".sp-notif-inbox-mark-all")).to_be_hidden()
        page.locator("[data-notif-chip='comment']").click()
        page.wait_for_url(re.compile(r"kind=comment"))
        expect(_items(page)).to_have_count(1)
        # The project field: type a key and submit with the noscript button.
        page.locator("#sp-notif-project").fill(project["key"].lower())
        page.locator(".sp-notif-filters button[type='submit']").click()
        page.wait_for_url(re.compile(r"project="))
        expect(page.locator("[data-filter-chip='project_key']")).to_contain_text(project["name"])
        expect(_items(page)).to_have_count(1)
        # Text that names no project: the empty list, the text kept in the field.
        page.locator("[data-filter-chip='project_key'] .sp-filter-chip-clear").click()
        page.locator("#sp-notif-project").fill("No such project anywhere")
        page.locator(".sp-notif-filters button[type='submit']").click()
        expect(page.locator(".sp-notif-project-nomatch")).to_be_visible()
        expect(page.locator("#sp-notif-project")).to_have_value("No such project anywhere")
        expect(_items(page)).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize("width", [1440, 390], ids=["desktop", "phone"])
def test_the_page_fits_the_viewport(
    auth_page: Page, api_client: httpx.Client, user_api: httpx.Client, project: dict, width: int
) -> None:
    made = _seed_mix(api_client, user_api, project)
    page = auth_page
    page.set_viewport_size({"width": width, "height": 1100 if width > 500 else 1500})
    _open(page)
    expect(_items(page)).to_have_count(5)

    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 0, overflow
    label = _item(page, made["mention"]["subject"]).locator(".sp-notif-kind-label")
    if width > 760:
        expect(label).to_be_visible()
    else:
        # Hidden text on narrow screens: still read out, not shown.
        expect(label).to_have_text("Mention")
        box = label.bounding_box()
        assert box is not None and box["width"] <= 1 and box["height"] <= 1
    for item in _items(page).all():
        box = item.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= width, box
        actions = item.locator(".sp-notif-actions").bounding_box()
        assert actions is not None and actions["x"] + actions["width"] <= width, actions
    for chip in page.locator(".sp-notif-chip").all():
        box = chip.bounding_box()
        assert box is not None and box["x"] + box["width"] <= width, box
    if os.environ.get("SP_SHOT"):
        page.mouse.move(0, 0)
        page.screenshot(path=f"{os.environ['SP_SHOT']}-inbox-{width}.png", full_page=True)


def test_the_project_field_suggests_projects_and_filters(
    auth_page: Page, api_client: httpx.Client, user_api: httpx.Client, project: dict
) -> None:
    other = create_project(api_client, prefix="INBY")
    _mention(api_client, project["key"], "Project filter mention")
    page = auth_page
    _open(page, "?kind=mention")
    field = page.locator("#sp-notif-project")
    field.fill(project["key"].lower())
    option = page.locator("#sp-filter-project_key-list [role='option']").first
    expect(option).to_contain_text(project["name"])
    expect(page.locator("#sp-filter-project_key-list")).not_to_contain_text(other["key"])
    option.click()
    page.wait_for_url(re.compile(rf"kind=mention.*project_key={project['key']}"))
    expect(page.locator("[data-filter-chip='project_key']")).to_contain_text(project["name"])
    expect(_items(page)).to_have_count(1)
    page.locator("[data-filter-chip='project_key'] .sp-filter-chip-clear").click()
    page.wait_for_url(re.compile(r"/my/notifications/\?kind=mention$"))
