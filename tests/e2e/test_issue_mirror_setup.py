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
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import asyncpg
import httpx
import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker
from tests.fixtures.forge_hooks import REPO, comment_payload, issues_payload

pytestmark = [pytest.mark.e2e]


def _in_fresh_loop(coro):
    # pytest-playwright runs an event loop of its own; use a fresh one elsewhere.
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _latest_delivery(integration_id: int) -> int:
    url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")

    async def _run() -> int:
        conn = await asyncpg.connect(url)
        try:
            return await conn.fetchval(
                "SELECT max(id) FROM repository_deliveries WHERE integration_id = $1", integration_id
            )
        finally:
            await conn.close()

    return _in_fresh_loop(_run())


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

    # GitHub sends an opened issue, signed with the repository's secret, and a comment on it.
    def _send(event: str, payload: dict) -> None:
        body = json.dumps(payload).encode()
        signature = "sha256=" + hmac.new(integration["secret"].encode(), body, hashlib.sha256).hexdigest()
        resp = httpx.post(
            str(api_client.base_url).rstrip("/") + urlparse(integration["hook_url"]).path,
            content=body,
            headers={
                "X-GitHub-Event": event,
                "X-GitHub-Delivery": f"e2e-mirror-{event}",
                "X-Hub-Signature-256": signature,
            },
            timeout=10,
        )
        assert resp.status_code == 202, resp.text
        assert _process(_latest_delivery(integration["id"])) == "processed"

    _send("issues", issues_payload(number=8, login="casey-example"))
    _send("issue_comment", comment_payload(number=8))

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
