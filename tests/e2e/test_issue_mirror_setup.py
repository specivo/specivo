"""E2E: turn on GitHub issue mirroring on the Repositories tab, receive an opened issue, see it linked.

There is no Celery worker in the browser tests: after the signed delivery is accepted, the test
processes it itself, as the worker would, against the same database.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import asyncpg
import httpx
import pytest
from playwright.sync_api import Page, Route, expect

from specivo.testing.e2e_base import create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.e2e.pages.calendar_page import join_as_developer
from tests.fixtures.forge_hooks import REPO, comment_payload, issues_payload

pytestmark = [pytest.mark.e2e]


def _in_fresh_loop(coro):
    # pytest-playwright runs an event loop of its own; use a fresh one elsewhere.
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _query(sql: str, *args: object) -> list[asyncpg.Record]:
    url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")

    async def _run() -> list[asyncpg.Record]:
        conn = await asyncpg.connect(url)
        try:
            return await conn.fetch(sql, *args)
        finally:
            await conn.close()

    return _in_fresh_loop(_run())


def _latest_delivery(integration_id: int) -> int:
    return _query("SELECT max(id) FROM repository_deliveries WHERE integration_id = $1", integration_id)[0][0]


def _process(row_id: int) -> str:
    """Run what the worker runs for the delivery; its result status."""

    async def _run() -> str:
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        from specivo.services.repository_hooks import process_delivery

        engine = create_async_engine(os.environ["DATABASE_URL"])
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                result = await process_delivery(session, row_id)
                await session.commit()
                return result.status if result is not None else "none"
        finally:
            await engine.dispose()

    return _in_fresh_loop(_run())


@pytest.fixture
def connected(api_client: httpx.Client) -> dict:
    """A project with a GitHub repository connected, mirroring not set up yet."""
    project = create_project(api_client, prefix="MIR")
    resp = api_client.post(
        f"/api/v1/projects/{project['key']}/repositories/",
        json={"provider": "github", "repo_full_name": REPO, "repo_url": f"https://github.com/{REPO}"},
    )
    assert resp.status_code == 201, resp.text
    return {"project": project, "integration": resp.json()}


def _send(api_client: httpx.Client, integration: dict, event: str, payload: dict) -> None:
    """Deliver *payload* as GitHub does, signed with the repository's secret, and process it."""
    body = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(integration["secret"].encode(), body, hashlib.sha256).hexdigest()
    resp = httpx.post(
        str(api_client.base_url).rstrip("/") + urlparse(integration["hook_url"]).path,
        content=body,
        headers={
            "X-GitHub-Event": event,
            "X-GitHub-Delivery": f"e2e-mirror-{uuid.uuid4().hex}",
            "X-Hub-Signature-256": signature,
        },
        timeout=10,
    )
    assert resp.status_code == 202, resp.text
    assert _process(_latest_delivery(integration["id"])) == "processed"


def _open_panel(page: Page, project_key: str) -> None:
    page.goto(f"/projects/{project_key}/settings/")
    page.get_by_role("button", name="Repositories", exact=True).click()
    page.get_by_test_id("repository-mirror-toggle").click()
    expect(page.get_by_test_id("issue-mirror-panel")).to_be_visible()


def test_mirror_an_opened_github_issue(admin_page: Page, api_client: httpx.Client, connected: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    key = connected["project"]["key"]
    integration = connected["integration"]
    _open_panel(admin_page, key)
    panel = admin_page.get_by_test_id("issue-mirror-panel")
    toggle = admin_page.get_by_test_id("repository-mirror-toggle")
    expect(toggle).to_have_attribute("aria-expanded", "true")

    # Turning it on suggests the current user as the person to tell.
    panel.get_by_test_id("issue-mirror-enabled").check()
    expect(panel.get_by_test_id("issue-mirror-notify-chip")).to_have_count(1)
    expect(panel.get_by_test_id("issue-mirror-private")).not_to_be_checked()
    expect(panel.get_by_test_id("issue-mirror-comments")).to_be_checked()

    # Saving without a tracker marks the tracker and puts the focus on it; nothing is sent.
    panel.get_by_test_id("issue-mirror-save").click()
    select = panel.get_by_test_id("issue-mirror-tracker")
    expect(select).to_have_attribute("aria-invalid", "true")
    expect(select).to_be_focused()
    expect(panel.get_by_test_id("issue-mirror-tracker-error")).to_be_visible()

    select.select_option(label="Bug")
    bug_id = select.input_value()
    expect(select).not_to_have_attribute("aria-invalid", "true")
    panel.get_by_test_id("issue-mirror-save").click()
    expect(panel.get_by_test_id("issue-mirror-message")).to_contain_text(
        "Saved. New issues on GitHub now create issues here."
    )
    expect(admin_page.get_by_test_id("repository-mirror-on")).to_be_visible()

    # Close gives the focus back to the row's button.
    panel.get_by_test_id("issue-mirror-close").click()
    expect(admin_page.get_by_test_id("issue-mirror-panel")).to_have_count(0)
    expect(toggle).to_be_focused()

    # Opened again on the same page, the person just saved keeps their name.
    toggle.click()
    expect(panel.get_by_test_id("issue-mirror-notify-chip")).to_have_count(1)
    expect(panel.locator(".sp-mirror-chip-unknown")).to_have_count(0)
    expect(panel.get_by_test_id("issue-mirror-tracker")).to_have_value(bug_id)
    panel.get_by_test_id("issue-mirror-close").click()
    expect(admin_page.get_by_test_id("issue-mirror-panel")).to_have_count(0)

    # GitHub sends an opened issue and a comment on it.
    _send(api_client, integration, "issues", issues_payload(number=8, login="casey-example"))
    _send(api_client, integration, "issue_comment", comment_payload(number=8))

    # The issue links the GitHub issue and its reporter, each in a new tab.
    issue = api_client.get(f"/api/v1/projects/{key}/issues/").json()["items"][0]
    admin_page.goto(f"/issue/{issue['key']}/")
    row = admin_page.get_by_test_id("issue-mirror-link")
    expect(row).to_have_attribute("data-state", "linked")
    ref = row.get_by_test_id("issue-mirror-link-ref")
    expect(ref).to_contain_text(f"{REPO}#8")
    expect(ref).to_have_attribute("href", f"https://github.com/{REPO}/issues/8")
    expect(ref).to_have_attribute("target", "_blank")
    expect(row.get_by_test_id("issue-mirror-reporter")).to_contain_text("casey-example")

    # The comment is marked, and the box below says that an answer stays here.
    copied = admin_page.locator(".journal-entry", has=admin_page.get_by_test_id("comment-from-forge"))
    expect(copied).to_contain_text("robin-example")
    expect(admin_page.get_by_test_id("comment-composer-hint")).to_contain_text("Nobody on GitHub sees it.")

    # The person told has it in their notifications.
    admin_page.goto("/my/notifications/")
    expect(admin_page.locator(".sp-notif-page").get_by_text(issue["key"]).first).to_be_visible()

    # The panel now names the last issue.
    _open_panel(admin_page, key)
    expect(admin_page.get_by_test_id("issue-mirror-last-issue")).to_have_text(issue["key"])
    tracker.assert_no_errors()


def _path(connected: dict) -> str:
    return f"/api/v1/projects/{connected['project']['key']}/repositories/{connected['integration']['id']}/"


def _mirror_into(api_client: httpx.Client, connected: dict, tracker: str, **more: object) -> dict[str, int]:
    """Turn mirroring on over the API; the ids of the trackers by name."""
    trackers = {row["name"]: row["id"] for row in _query("SELECT id, name FROM trackers")}
    block = {"enabled": True, "tracker_id": trackers[tracker], **more}
    resp = api_client.patch(_path(connected), json={"settings": {"issue_mirror": block}})
    assert resp.status_code == 200, resp.text
    return trackers


def _stored(api_client: httpx.Client, connected: dict) -> dict:
    return api_client.get(_path(connected)).json()["settings"]["issue_mirror"]


def test_a_label_rule_gives_a_new_issue_its_tracker(
    admin_page: Page, api_client: httpx.Client, connected: dict
) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    trackers = _mirror_into(api_client, connected, "Bug")
    key, integration = connected["project"]["key"], connected["integration"]
    _open_panel(admin_page, key)
    panel = admin_page.get_by_test_id("issue-mirror-panel")
    expect(panel.get_by_test_id("issue-mirror-no-rules")).to_be_visible()
    expect(panel.get_by_test_id("issue-mirror-defaults")).to_contain_text("Bug")

    # Two rules, each from the keyboard; the first is saved half filled once.
    add = panel.get_by_test_id("issue-mirror-rule-add")
    rules = panel.get_by_test_id("issue-mirror-rule")
    add.press("Enter")
    expect(rules.nth(0).get_by_test_id("issue-mirror-rule-kind")).to_be_focused()
    rules.nth(0).get_by_test_id("issue-mirror-rule-value").fill("enhancement")
    panel.get_by_test_id("issue-mirror-save").click()
    target = rules.nth(0).get_by_test_id("issue-mirror-rule-target")
    expect(target).to_have_attribute("aria-invalid", "true")
    expect(target).to_be_focused()
    target.select_option(label="Bug")
    add.press("Enter")
    rules.nth(1).get_by_test_id("issue-mirror-rule-value").fill("enhancement")
    rules.nth(1).get_by_test_id("issue-mirror-rule-target").select_option(label="Feature")

    # Moved up with the keyboard: the button keeps the focus and the list says where the rule went.
    up = rules.nth(1).get_by_test_id("issue-mirror-rule-up")
    up.focus()
    admin_page.keyboard.press("Enter")
    expect(panel.get_by_test_id("issue-mirror-rule-news")).to_have_text("Moved to position 1 of 2.")
    moved = rules.nth(0).get_by_test_id("issue-mirror-rule-up")
    expect(moved).to_be_focused()
    expect(moved).to_have_attribute("aria-disabled", "true")
    expect(rules.nth(0).get_by_test_id("issue-mirror-rule-target")).to_have_value(str(trackers["Feature"]))

    # A label typed and not added is saved too.
    panel.get_by_test_id("issue-mirror-without-labels").fill("wontfix")
    panel.get_by_test_id("issue-mirror-save").click()
    expect(panel.get_by_test_id("issue-mirror-message")).to_contain_text("Saved.")
    stored = _stored(api_client, connected)
    assert [rule["target_id"] for rule in stored["rules"]] == [trackers["Feature"], trackers["Bug"]]
    assert stored["filters"]["without_labels"] == ["wontfix"]

    payload = issues_payload(number=8, login="casey-example")
    payload["issue"]["labels"] = [{"id": 1, "name": "Enhancement"}]
    _send(api_client, integration, "issues", payload)
    issue = api_client.get(f"/api/v1/projects/{key}/issues/").json()["items"][0]
    assert issue["tracker"]["id"] == trackers["Feature"]

    # Trying says which rule decided, and changes nothing.
    panel.get_by_test_id("issue-mirror-try-number").fill("9")
    panel.get_by_test_id("issue-mirror-try-button").click()
    expect(panel.get_by_test_id("issue-mirror-try-error")).to_contain_text("No issue with this number")
    panel.get_by_test_id("issue-mirror-try-number").fill("8")
    admin_page.keyboard.press("Enter")
    result = panel.get_by_test_id("issue-mirror-try-result")
    expect(result).to_contain_text(issue["key"])
    expect(result.locator('[data-field="tracker"]')).to_contain_text("Feature")
    expect(result.locator('[data-field="tracker"]')).to_contain_text("from rule 1")
    expect(result.get_by_test_id("issue-mirror-try-rule")).to_have_text(
        ["Rule 1: matches", "Rule 2: matches, but another rule decides"]
    )

    # Another order makes the result out of date.
    rules.nth(1).get_by_test_id("issue-mirror-rule-remove").click()
    expect(result).to_have_count(0)
    # The number that is not mirrored was answered with a 404, which the browser logs.
    assert [error for error in tracker.errors if "404" not in error] == []
    assert tracker.page_errors == []


def test_rules_saved_elsewhere_are_not_overwritten(admin_page: Page, api_client: httpx.Client, connected: dict) -> None:
    trackers = _mirror_into(api_client, connected, "Bug")
    _open_panel(admin_page, connected["project"]["key"])
    panel = admin_page.get_by_test_id("issue-mirror-panel")
    panel.get_by_test_id("issue-mirror-rule-add").click()
    value = panel.get_by_test_id("issue-mirror-rule-value")
    value.fill("mine")
    panel.get_by_test_id("issue-mirror-rule-target").select_option(label="Feature")

    theirs = {"source": "label", "value": "theirs", "target": "tracker", "target_id": trackers["Bug"]}
    _mirror_into(api_client, connected, "Bug", rules=[theirs])
    panel.get_by_test_id("issue-mirror-save").click()
    conflict = panel.get_by_test_id("sp-mirror-conflict")
    expect(conflict).to_be_focused()
    expect(conflict).to_contain_text("someone changed these settings")
    expect(value).to_have_value("mine")
    assert _stored(api_client, connected)["rules"] == [theirs]

    # Their own, after being told.
    panel.get_by_test_id("sp-mirror-conflict-use-mine").click()
    expect(panel.get_by_test_id("issue-mirror-message")).to_contain_text("Saved.")
    expect(conflict).to_have_count(0)
    assert [rule["value"] for rule in _stored(api_client, connected)["rules"]] == ["mine"]

    # Or the saved ones.
    _mirror_into(api_client, connected, "Bug", rules=[theirs])
    panel.get_by_test_id("issue-mirror-save").click()
    panel.get_by_test_id("sp-mirror-conflict-use-saved").click()
    expect(value).to_have_value("theirs")
    expect(conflict).to_have_count(0)


def test_the_edit_dialog_and_the_panel_know_of_each_other(
    admin_page: Page, api_client: httpx.Client, connected: dict
) -> None:
    """A save in the dialog is no conflict for the open panel; one from elsewhere is, in the dialog too."""
    trackers = _mirror_into(api_client, connected, "Bug")
    _open_panel(admin_page, connected["project"]["key"])
    panel = admin_page.get_by_test_id("issue-mirror-panel")
    edit = admin_page.get_by_test_id("repository-row").get_by_role("button", name="Edit", exact=True)
    save, scope = admin_page.get_by_test_id("repository-save"), admin_page.locator("#repository-scope")
    dialog_conflict = admin_page.get_by_test_id("repository-conflict")

    edit.click()
    scope.select_option("project_and_subprojects")
    save.click()
    expect(scope).to_be_hidden()
    panel.get_by_test_id("issue-mirror-without-labels").fill("wontfix")
    panel.get_by_test_id("issue-mirror-save").click()
    expect(panel.get_by_test_id("issue-mirror-message")).to_contain_text("Saved.")
    expect(panel.get_by_test_id("sp-mirror-conflict")).to_have_count(0)

    # Someone else saves while the dialog is open: load theirs, then replace them.
    path = _path(connected)
    for choice, expected in (("use-saved", "project"), ("use-mine", "project_and_subprojects")):
        api_client.patch(path, json={"scope": "project_and_subprojects"})
        admin_page.reload()
        admin_page.get_by_role("button", name="Repositories", exact=True).click()
        edit.click()
        api_client.patch(path, json={"scope": "project"})
        save.click()
        expect(dialog_conflict).to_be_focused()
        expect(scope).to_have_value("project_and_subprojects")
        assert api_client.get(path).json()["scope"] == "project"
        admin_page.get_by_test_id(f"repository-conflict-{choice}").click()
        expect(dialog_conflict).to_have_count(0)
        if choice == "use-saved":
            expect(scope).to_have_value(expected)
            save.click()
        expect(scope).to_be_hidden()
        assert api_client.get(path).json()["scope"] == expected
    assert _stored(api_client, connected)["tracker_id"] == trackers["Bug"]

    # Closed before the answer is there: nothing is saved after all.
    edit.click()
    scope.select_option("project")
    api_client.patch(path, json={"settings": {"commands_enabled": True}})
    save.click()
    expect(dialog_conflict).to_be_focused()
    waiting: list[Route] = []
    admin_page.route(f"**{path}", lambda route: waiting.append(route))
    with admin_page.expect_request(f"**{path}"):
        admin_page.get_by_test_id("repository-conflict-use-mine").click()
    admin_page.locator(".sp-modal-close:visible").click()
    expect(scope).to_be_hidden()
    sent: list[str] = []
    admin_page.on("request", lambda request: sent.append(request.method))
    with admin_page.expect_response(f"**{path}"):
        waiting[0].continue_()
    admin_page.wait_for_timeout(300)
    assert "PATCH" not in sent
    assert api_client.get(path).json()["scope"] == "project_and_subprojects"


def test_edit_repository_returns_to_save_if_the_conflict_retry_fails(
    admin_page: Page, api_client: httpx.Client, connected: dict
) -> None:
    _open_panel(admin_page, connected["project"]["key"])
    admin_page.get_by_test_id("repository-row").get_by_role("button", name="Edit", exact=True).click()
    path = _path(connected)
    assert api_client.patch(path, json={"scope": "project_and_subprojects"}).is_success
    save = admin_page.get_by_test_id("repository-save")
    save.click()
    expect(admin_page.get_by_test_id("repository-conflict")).to_be_focused()

    def fail_retry(route: Route) -> None:
        if route.request.method == "PATCH":
            route.fulfill(status=400, json={"errors": [{"message": "Repository settings could not be saved."}]})
        else:
            route.continue_()

    admin_page.route(f"**{path}", fail_retry)
    admin_page.get_by_test_id("repository-conflict-use-mine").click()
    expect(admin_page.get_by_text("Repository settings could not be saved.")).to_be_visible()
    expect(save).to_be_focused()


def test_a_half_filled_rule_is_shown_when_mirroring_is_turned_off(
    admin_page: Page, api_client: httpx.Client, connected: dict
) -> None:
    _mirror_into(api_client, connected, "Bug")
    _open_panel(admin_page, connected["project"]["key"])
    panel = admin_page.get_by_test_id("issue-mirror-panel")
    panel.get_by_test_id("issue-mirror-rule-add").click()
    panel.get_by_test_id("issue-mirror-rule-value").fill("bug")
    panel.get_by_test_id("issue-mirror-enabled").uncheck()
    panel.get_by_test_id("issue-mirror-save").click()
    expect(panel.get_by_test_id("issue-mirror-rule-target")).to_be_focused()


def test_a_person_and_a_tag_are_searched(
    admin_page: Page, api_client: httpx.Client, connected: dict, e2e_seed_data: dict
) -> None:
    key = connected["project"]["key"]
    _mirror_into(api_client, connected, "Bug")
    assert api_client.post(f"/api/v1/projects/{key}/tags/", json={"name": "frontend"}).status_code == 201
    # The search lists the project's members.
    me = _query("SELECT id FROM users WHERE login = $1", e2e_seed_data["admin_login"])[0][0]
    join_as_developer(api_client, key, me)
    _open_panel(admin_page, key)
    panel = admin_page.get_by_test_id("issue-mirror-panel")
    rules = panel.get_by_test_id("issue-mirror-rule")
    for index, (kind, value, field, search) in enumerate(
        (
            ("label:tag", "ui", "issue-mirror-rule-tag", "front"),
            ("assignee:assignee", "casey-example", "issue-mirror-rule-person", e2e_seed_data["admin_login"]),
        )
    ):
        panel.get_by_test_id("issue-mirror-rule-add").click()
        row = rules.nth(index)
        expect(row.get_by_test_id("issue-mirror-rule-kind")).to_be_focused()
        row.get_by_test_id("issue-mirror-rule-kind").select_option(kind)
        row.get_by_test_id("issue-mirror-rule-value").fill(value)
        row.get_by_test_id(field).fill(search)
        expect(row.locator('li[role="option"]').first).to_be_visible()
        admin_page.keyboard.press("Enter")
        expect(row.get_by_test_id("issue-mirror-rule-picked")).to_be_visible()
    ids = admin_page.evaluate("[...document.querySelectorAll('[id]')].map((el) => el.id)")
    assert len([i for i in ids if i.startswith("sp-mirror-")]) == len({i for i in ids if i.startswith("sp-mirror-")})
    panel.get_by_test_id("issue-mirror-save").click()
    expect(panel.get_by_test_id("issue-mirror-message")).to_contain_text("Saved.")
    assert [rule["target"] for rule in _stored(api_client, connected)["rules"]] == ["tag", "assignee"]


def test_another_name_than_the_reported_one_is_warned_about(
    admin_page: Page, api_client: httpx.Client, connected: dict
) -> None:
    _mirror_into(api_client, connected, "Bug")
    first = issues_payload(number=7, issue_id=7001, repo_updated_at="2026-12-20T10:00:00Z")
    renamed = issues_payload(number=8, issue_id=8001, repo="acme/new-name", repo_updated_at="2026-12-21T10:00:00Z")
    _send(api_client, connected["integration"], "issues", first)
    _send(api_client, connected["integration"], "issues", renamed)
    admin_page.goto(f"/projects/{connected['project']['key']}/settings/")
    admin_page.get_by_role("button", name="Repositories", exact=True).click()
    notice = admin_page.get_by_test_id("repository-rename")
    expect(notice).to_contain_text("acme/new-name")

    row = admin_page.get_by_test_id("repository-row")
    row.get_by_role("button", name="Edit", exact=True).click()
    name, warning = admin_page.get_by_test_id("repository-name"), admin_page.get_by_test_id("repository-other-warning")
    expect(warning).to_be_hidden()
    name.fill("acme/something-else")
    expect(warning).to_contain_text("This connects another repository.")
    name.fill("acme/new-name")
    expect(warning).to_be_hidden()
    admin_page.locator(".sp-modal-close:visible").click()

    # Confirmed by someone else while the dialog is open here: replacing their settings keeps the new
    # address when it was not touched, and warns before another one is saved.
    api_client.patch(_path(connected), json={"confirm_reported_name": "acme/new-name"})
    save, replace = (admin_page.get_by_test_id(f"repository-{x}") for x in ("save", "conflict-use-mine"))
    row.get_by_role("button", name="Edit", exact=True).click()
    save.click()
    replace.click()
    expect(name).to_be_hidden()
    assert api_client.get(_path(connected)).json()["repo_full_name"] == "acme/new-name"

    row.get_by_role("button", name="Edit", exact=True).click()
    name.fill("acme/something-else")
    api_client.patch(_path(connected), json={"scope": "project_and_subprojects"})
    save.click()
    replace.click()
    expect(name).to_be_focused()
    expect(warning).to_contain_text("This connects another repository.")
    assert api_client.get(_path(connected)).json()["repo_full_name"] == "acme/new-name"
    admin_page.locator(".sp-modal-close:visible").click()


def test_a_reported_name_is_confirmed_on_its_row(admin_page: Page, api_client: httpx.Client, connected: dict) -> None:
    _mirror_into(api_client, connected, "Bug")
    _send(
        api_client, connected["integration"], "issues", issues_payload(number=7, repo_updated_at="2026-12-20T10:00:00Z")
    )
    renamed = issues_payload(number=8, issue_id=8001, repo="acme/new-name", repo_updated_at="2026-12-21T10:00:00Z")
    _send(api_client, connected["integration"], "issues", renamed)
    admin_page.goto(f"/projects/{connected['project']['key']}/settings/")
    admin_page.get_by_role("button", name="Repositories", exact=True).click()
    notice = admin_page.get_by_test_id("repository-rename")
    admin_page.get_by_test_id("repository-rename-confirm").click()
    expect(admin_page.get_by_test_id("repository-notice")).to_contain_text("acme/new-name")
    expect(notice).to_have_count(0)
    expect(admin_page.get_by_test_id("repository-mirror-toggle")).to_be_focused()
    assert api_client.get(_path(connected)).json()["repo_full_name"] == "acme/new-name"


def test_the_replay_key_is_shown_once_and_removed(admin_page: Page, api_client: httpx.Client, connected: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    _mirror_into(api_client, connected, "Bug")
    key = connected["project"]["key"]
    _open_panel(admin_page, key)
    section = admin_page.get_by_test_id("issue-mirror-replay")
    make = section.get_by_test_id("issue-mirror-replay-make")
    remove = section.get_by_test_id("issue-mirror-replay-remove")
    expect(make).to_have_accessible_name("Make a replay key")
    expect(remove).to_be_hidden()

    make.click()
    expect(section.get_by_test_id("issue-mirror-replay-shown")).to_be_focused()
    shown = section.get_by_test_id("issue-mirror-replay-key").text_content() or ""
    expect(section.get_by_test_id("issue-mirror-replay-url")).to_have_text(connected["integration"]["hook_url"])

    # It signs a new issue.
    replayed = {**connected["integration"], "secret": shown}
    _send(api_client, replayed, "issues", issues_payload(number=8))
    issues = api_client.get(f"/api/v1/projects/{key}/issues/").json()["items"]
    assert len(issues) == 1

    section.get_by_test_id("issue-mirror-replay-dismiss").click()
    expect(make).to_be_focused()
    _open_panel(admin_page, key)
    expect(section.get_by_test_id("issue-mirror-replay-exists")).to_be_visible()
    expect(section.get_by_test_id("issue-mirror-replay-key")).to_have_count(0)
    assert shown not in admin_page.content()

    # Still there, to be removed, while mirroring is off.
    admin_page.get_by_test_id("issue-mirror-enabled").uncheck()
    expect(section).to_be_visible()
    admin_page.get_by_test_id("issue-mirror-enabled").check()
    remove.click()
    expect(section.get_by_test_id("issue-mirror-replay-message")).to_contain_text("removed")
    expect(remove).to_be_hidden()
    expect(make).to_be_focused()
    assert api_client.get(_path(connected)).json()["has_replay_key"] is False
    tracker.assert_no_errors()
