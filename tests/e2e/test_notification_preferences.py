"""The Notifications card of /my/preferences/ against a real server.

``e2e_user`` changes their settings in the browser (``auth_page``); the admin
(``api_client``) acts on issues the user watches:

- the card shows the defaults; a change is saved and kept after a reload;
- in-app off for status and field changes: a status change by another user
  creates no inbox item (a comment still does);
- a project override is added with the "Add project" field from the keyboard,
  changed, saved, kept, and removed again;
- every checkbox has a programmatic label; the card works with the keyboard;
- the card fits at 1440 px and 390 px, its controls line up.

Set ``SP_SHOT`` to a path prefix to save screenshots of the layout test.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor

import asyncpg
import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.test_form_control_sizing import _check

pytestmark = [pytest.mark.e2e]

USER_LOGIN = "e2e_user"
PAGE = "/my/preferences/"
API = "/api/v1/notification-preferences/"
CARD = "#notifications"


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


def _reset(client: httpx.Client) -> None:
    current = client.get(API).json()
    body = {
        "categories": {
            "direct": {"in_app": True, "email": True},
            "comments": {"in_app": True, "email": True},
            "changes": {"in_app": True, "email": False},
            "system": {"in_app": True, "email": True},
        },
        "projects": dict.fromkeys(current["projects"]),
        "agent_activity": "all",
        "email_delay_minutes": 10,
        "live_announcements": True,
    }
    resp = client.put(API, json=body)
    assert resp.status_code == 200, resp.text


@pytest.fixture
def user_api(e2e_server: str, _user_auth: tuple[str, list[dict]]) -> Generator[httpx.Client]:
    """The reading user's API client; preferences are the defaults before and after each test."""
    token, _ = _user_auth
    client = httpx.Client(base_url=e2e_server, timeout=10, headers={"Authorization": f"Bearer {token}"})
    _reset(client)
    yield client
    _reset(client)
    client.close()


@pytest.fixture
def project(api_client: httpx.Client) -> dict:
    """A project the reading user is a member of."""
    created = create_project(api_client, prefix="NPRF")
    role_id = _db_value(
        "INSERT INTO roles (name, permissions) VALUES ($1, '[\"view_issues\"]'::jsonb) RETURNING id",
        f"Prefs {created['key']}",
    )
    user_id = _db_value("SELECT id FROM users WHERE lower(login) = $1", USER_LOGIN)
    resp = api_client.post(
        f"/api/v1/projects/{created['key']}/members/", json={"user_id": user_id, "role_ids": [role_id]}
    )
    assert resp.status_code in (200, 201), resp.text
    return created


def _open(page: Page) -> None:
    page.goto(PAGE + "#notifications")
    page.wait_for_load_state("networkidle")
    expect(page.locator(CARD)).to_be_visible()


def _cell(page: Page, category: str, channel: str, scope: str = CARD + " form > .sp-np-grid"):
    return page.locator(f'{scope} [data-np-cell="{category}-{channel}"]')


def _save(page: Page) -> None:
    page.locator(CARD).get_by_role("button", name="Save").click()
    expect(page.locator(CARD + " .sp-np-message .sp-msg-success")).to_have_text("Notification settings saved.")


def test_defaults_then_a_change_is_kept_after_reload(auth_page: Page, user_api: httpx.Client) -> None:
    page = auth_page
    _open(page)

    expect(_cell(page, "direct", "in_app")).to_be_checked()
    expect(_cell(page, "direct", "in_app")).to_be_disabled()
    expect(_cell(page, "comments", "email")).to_be_checked()
    expect(_cell(page, "changes", "in_app")).to_be_checked()
    expect(_cell(page, "changes", "email")).not_to_be_checked()
    expect(page.locator("#sp-np-agent")).to_have_value("all")
    expect(page.locator("#sp-np-delay")).to_have_value("10")
    expect(page.locator("#sp-np-live")).to_be_checked()
    expect(page.locator(CARD)).not_to_contain_text("future release")

    _cell(page, "changes", "email").check()
    page.locator("#sp-np-agent").select_option("important")
    page.locator("#sp-np-delay").fill("25")
    page.locator("#sp-np-live").uncheck()
    _save(page)

    page.reload()
    page.wait_for_load_state("networkidle")
    expect(_cell(page, "changes", "email")).to_be_checked()
    expect(page.locator("#sp-np-agent")).to_have_value("important")
    expect(page.locator("#sp-np-delay")).to_have_value("25")
    expect(page.locator("#sp-np-live")).not_to_be_checked()
    assert user_api.get(API).json()["categories"]["changes"] == {"in_app": True, "email": True}


def test_an_invalid_delay_is_refused_in_place(auth_page: Page, user_api: httpx.Client) -> None:
    page = auth_page
    _open(page)
    page.locator("#sp-np-delay").fill("90")
    page.locator(CARD).get_by_role("button", name="Save").click()

    expect(page.locator(CARD + " .sp-msg-danger")).to_contain_text("0 to 60")
    expect(page.locator("#sp-np-delay")).to_be_focused()
    expect(page.locator("#sp-np-delay")).to_have_attribute("aria-invalid", "true")
    assert user_api.get(API).json()["email_delay_minutes"] == 10


def test_in_app_off_for_changes_hides_status_changes(
    auth_page: Page, user_api: httpx.Client, api_client: httpx.Client, project: dict
) -> None:
    page = auth_page
    _open(page)
    _cell(page, "changes", "in_app").uncheck()
    _save(page)

    issue = create_issue(api_client, project["key"], "Checkout button misaligned on tablets")
    assert user_api.post(f"/api/v1/issues/{issue['key']}/watchers/").status_code == 201
    current = api_client.get(f"/api/v1/issues/{issue['key']}/").json()
    other_status = _db_value(
        "SELECT s.id FROM issue_statuses s, issues i WHERE i.project_key = $1 AND i.sequence_number = $2 "
        "AND s.id <> i.status_id ORDER BY s.id LIMIT 1",
        project["key"],
        int(issue["key"].rsplit("-", 1)[1]),
    )
    resp = api_client.patch(
        f"/api/v1/issues/{issue['key']}/", json={"status_id": other_status, "lock_version": current["lock_version"]}
    )
    assert resp.status_code == 200, resp.text
    resp = api_client.post(f"/api/v1/issues/{issue['key']}/journals/", json={"notes": "Fixed in the next build."})
    assert resp.status_code == 201, resp.text

    items = user_api.get("/api/v1/notifications/", params={"issue_ref": issue["key"], "state": "all"}).json()["items"]
    assert [i["kind"] for i in items] == ["comment"]


def test_a_project_override_from_the_keyboard(auth_page: Page, user_api: httpx.Client, project: dict) -> None:
    page = auth_page
    _open(page)
    expect(page.locator(CARD + " .sp-np-empty")).to_be_visible()

    field = page.get_by_test_id("np-add-project")
    field.focus()
    field.press_sequentially(project["key"])
    # Wait for the answer to the whole key (earlier keystrokes list other projects).
    rows = page.locator("#sp-pick-sp-np-add-project-list .sp-ac-row")
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text(project["key"])
    expect(rows.first).to_have_attribute("aria-selected", "true")
    # The first suggestion is active once the list has loaded; Enter picks it.
    page.keyboard.press("Enter")

    item = page.locator(f'[data-np-project="{project["key"]}"]')
    expect(item).to_be_visible()
    expect(item.locator("summary")).to_be_focused()
    expect(field).to_have_value("")
    scope = f'[data-np-project="{project["key"]}"] .sp-np-grid'
    # The new override starts as a copy of the global grid.
    expect(_cell(page, "changes", "in_app", scope)).to_be_checked()

    # Keyboard only: Tab from the summary into the grid, Space toggles.
    page.keyboard.press("Tab")
    expect(_cell(page, "direct", "email", scope)).to_be_focused()
    page.keyboard.press("Space")
    expect(_cell(page, "direct", "email", scope)).not_to_be_checked()
    _cell(page, "changes", "in_app", scope).focus()
    page.keyboard.press("Space")
    page.locator(CARD).get_by_role("button", name="Save").focus()
    page.keyboard.press("Enter")
    expect(page.locator(CARD + " .sp-msg-success")).to_be_visible()

    doc = user_api.get(API).json()
    assert doc["projects"][project["key"]]["direct"] == {"in_app": True, "email": False}
    assert doc["projects"][project["key"]]["changes"] == {"in_app": False, "email": False}

    page.reload()
    page.wait_for_load_state("networkidle")
    item = page.locator(f'[data-np-project="{project["key"]}"]')
    expect(item.locator("summary")).to_contain_text(project["name"])
    item.locator("summary").click()
    expect(_cell(page, "changes", "in_app", scope)).not_to_be_checked()

    item.get_by_role("button", name="Remove override").click()
    expect(item).to_have_count(0)
    expect(field).to_be_focused()
    _save(page)
    assert user_api.get(API).json()["projects"] == {}


def test_an_untouched_project_keeps_its_rows_and_follows_the_grid_above(
    auth_page: Page, user_api: httpx.Client, project: dict
) -> None:
    key = project["key"]
    user_api.put(API, json={"projects": {key: {"changes": {"in_app": False, "email": False}}}})
    page = auth_page
    _open(page)
    item = page.locator(f'[data-np-project="{key}"]')
    item.locator("summary").click()
    scope = f'[data-np-project="{key}"] .sp-np-grid'

    # Comments are not overridden: they show the global choice, marked as inherited.
    expect(item.locator('[data-np-same="comments"]')).to_be_visible()
    expect(item.locator('[data-np-same="changes"]')).to_be_hidden()
    expect(_cell(page, "comments", "email", scope)).to_be_checked()
    _cell(page, "comments", "email").uncheck()
    expect(_cell(page, "comments", "email", scope)).not_to_be_checked()
    expect(_cell(page, "changes", "in_app", scope)).not_to_be_checked()

    # Saving the global change does not pin the project's other categories.
    _save(page)
    doc = user_api.get(API).json()
    assert doc["categories"]["comments"] == {"in_app": True, "email": False}
    assert doc["projects"] == {key: {"changes": {"in_app": False, "email": False}}}

    # Changing one row makes only that row an override; the others keep following.
    _cell(page, "direct", "email", scope).uncheck()
    expect(item.locator('[data-np-same="direct"]')).to_be_hidden()
    expect(item.locator('[data-np-same="comments"]')).to_be_visible()
    _save(page)
    assert user_api.get(API).json()["projects"][key] == {
        "direct": {"in_app": True, "email": False},
        "changes": {"in_app": False, "email": False},
    }

    # Editing a row back to the global values makes it inherited again.
    _cell(page, "direct", "email", scope).check()
    expect(item.locator('[data-np-same="direct"]')).to_be_visible()
    _save(page)
    assert user_api.get(API).json()["projects"][key] == {"changes": {"in_app": False, "email": False}}


def test_one_changed_row_stays_an_override_and_the_rest_follow_the_grid_above(
    auth_page: Page, user_api: httpx.Client, project: dict
) -> None:
    key = project["key"]
    page = auth_page
    _open(page)
    field = page.get_by_test_id("np-add-project")
    field.focus()
    field.press_sequentially(key)
    rows = page.locator("#sp-pick-sp-np-add-project-list .sp-ac-row")
    expect(rows).to_have_count(1)
    expect(rows.first).to_have_attribute("aria-selected", "true")
    page.keyboard.press("Enter")
    item = page.locator(f'[data-np-project="{key}"]')
    scope = f'[data-np-project="{key}"] .sp-np-grid'
    for category in ("direct", "comments", "changes"):
        expect(item.locator(f'[data-np-same="{category}"]')).to_be_visible()

    # One row differs: only it is stored.
    _cell(page, "changes", "email", scope).check()
    expect(item.locator('[data-np-same="changes"]')).to_be_hidden()
    _save(page)
    assert user_api.get(API).json()["projects"] == {key: {"changes": {"in_app": True, "email": True}}}

    # A later global change reaches the inherited rows, not the override.
    page.reload()
    page.wait_for_load_state("networkidle")
    item.locator("summary").click()
    _cell(page, "comments", "email").uncheck()
    expect(_cell(page, "comments", "email", scope)).not_to_be_checked()
    expect(item.locator('[data-np-same="comments"]')).to_be_visible()
    expect(_cell(page, "changes", "email", scope)).to_be_checked()
    _save(page)
    doc = user_api.get(API).json()
    assert doc["categories"]["comments"] == {"in_app": True, "email": False}
    assert doc["projects"] == {key: {"changes": {"in_app": True, "email": True}}}


def test_every_checkbox_has_a_label(auth_page: Page, user_api: httpx.Client) -> None:
    page = auth_page
    _open(page)
    for name in (
        "Mentions and assignments, In-app (always on)",
        "Mentions and assignments, E-mail",
        "Comments, In-app",
        "Comments, E-mail",
        "Status and field changes, In-app",
        "Status and field changes, E-mail",
        "Announce live changes to screen readers",
    ):
        expect(page.locator(CARD).get_by_role("checkbox", name=name, exact=True)).to_have_count(1)
    expect(page.get_by_label("AI and automation activity")).to_be_visible()
    expect(page.get_by_label("Delay before e-mail for comments (minutes)")).to_be_visible()


@pytest.mark.parametrize("width", [1440, 390], ids=["desktop", "phone"])
def test_the_card_fits(auth_page: Page, user_api: httpx.Client, project: dict, width: int) -> None:
    page = auth_page
    page.set_viewport_size({"width": width, "height": 1000})
    user_api.put(API, json={"projects": {project["key"]: {"changes": {"in_app": False, "email": False}}}})
    _check(page, PAGE)
    page.locator(f'[data-np-project="{project["key"]}"] summary').click()

    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 0, f"the page scrolls sideways by {overflow}px at {width}px"
    card = page.locator(CARD).bounding_box()
    assert card is not None and card["x"] >= 0 and card["x"] + card["width"] <= width
    # The grid's checkbox columns stay on screen.
    for box in page.locator(CARD + " .sp-np-cell input").evaluate_all(
        "els => els.map(e => e.getBoundingClientRect().right)"
    ):
        assert box <= width

    if os.environ.get("SP_SHOT"):
        page.locator(CARD).scroll_into_view_if_needed()
        page.locator(CARD).screenshot(path=f"{os.environ['SP_SHOT']}-{width}.png")
