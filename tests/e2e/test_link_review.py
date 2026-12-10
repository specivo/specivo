"""E2E: where a link came from, and confirming a concept, in an issue's Links block.

The concept mention is written straight in the database, the way an
extraction run stores it, because the browser suite has no model and no
Celery worker. The admin may edit the issue and gets Confirm and Reject;
clicking Confirm swaps the block in place and changes the label. A reader
who may only view issues sees the label and no buttons.
"""

from __future__ import annotations

import asyncio
import os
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


@pytest.fixture
def mentioned(api_client: httpx.Client) -> dict:
    """An issue with one unconfirmed concept mention, and the regular user as a reader of its project."""
    project = create_project(api_client, prefix="LRE")
    key = project["key"]
    issue = create_issue(api_client, key, "Reconcile the ledger")
    _db_value(
        "UPDATE projects SET settings = coalesce(settings, '{}'::jsonb) || '{\"concept_extraction\": true}'::jsonb"
        " WHERE id = $1 RETURNING id",
        project["id"],
    )
    concept_id = _db_value(
        "INSERT INTO entity_concepts (project_id, name, normalized, kind) VALUES ($1, 'Ledger', 'ledger', 'feature') "
        "RETURNING id",
        project["id"],
    )
    _db_value(
        "INSERT INTO concept_mentions (concept_id, source_issue_id, passage, span_start, span_end, confidence, origin,"
        " origin_detail, created_autonomous) VALUES ($1, $2, 'ledger', 14, 20, 0.9, 'llm', 'small-model', true)"
        " RETURNING id",
        concept_id,
        issue["id"],
    )
    role_id = _db_value(
        "INSERT INTO roles (name, permissions, issues_visibility) VALUES ($1, '[\"view_issues\"]'::jsonb, 'all') "
        "RETURNING id",
        f"Reader {key}",
    )
    user_id = _db_value("SELECT id FROM users WHERE lower(login) = $1", USER_LOGIN)
    resp = api_client.post(f"/api/v1/projects/{key}/members/", json={"user_id": user_id, "role_ids": [role_id]})
    assert resp.status_code in (200, 201), resp.text
    return issue


def _open_links(page: Page, ref: str):
    page.goto(f"/issue/{ref}/")
    # htmx wires up swapped-in forms only when the swap settles, a moment after
    # the content shows; a key pressed in between submits the form natively.
    page.evaluate(
        "window.__mentionsSettled = false;"
        " document.body.addEventListener('htmx:afterSettle', (e) => {"
        " if (e.detail.target && e.detail.target.id === 'issue-mentions') window.__mentionsSettled = true; });"
    )
    page.locator(".activity-tab", has_text="Relations").click()
    concepts = page.locator("#issue-mentions").get_by_test_id("link-concepts")
    expect(concepts).to_be_visible()
    page.wait_for_function("window.__mentionsSettled === true")
    return concepts


def test_confirm_changes_the_label_in_place(admin_page: Page, mentioned: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    concepts = _open_links(admin_page, mentioned["key"])
    row = concepts.locator(".sp-backlinks-row", has_text="Ledger")
    expect(row.get_by_test_id("link-origin")).to_have_text("LLM (autonomous), not confirmed")
    admin_page.evaluate("window.__noReload = true")

    row.get_by_test_id("link-confirm").focus()
    admin_page.keyboard.press("Enter")

    concepts = admin_page.locator("#issue-mentions").get_by_test_id("link-concepts")
    row = concepts.locator(".sp-backlinks-row", has_text="Ledger")
    expect(row.get_by_test_id("link-origin")).to_contain_text("accepted by e2e_admin")
    expect(row.get_by_test_id("link-confirm")).to_have_count(0)
    expect(row.get_by_test_id("link-reject")).to_be_visible()
    expect(admin_page.locator("#issue-mentions")).to_contain_text("Confirmed.")
    # The pressed button is gone with the old block: focus moves to the message, which is read out.
    expect(admin_page.locator("#issue-mentions [data-sp-swap-focus]")).to_be_focused()
    assert admin_page.evaluate("window.__noReload") is True  # no page reload happened
    tracker.assert_no_errors()


def test_a_reader_sees_the_label_and_no_buttons(auth_page: Page, mentioned: dict) -> None:
    tracker = ConsoleErrorTracker().attach(auth_page)
    concepts = _open_links(auth_page, mentioned["key"])
    row = concepts.locator(".sp-backlinks-row", has_text="Ledger")
    expect(row.get_by_test_id("link-origin")).to_have_text("LLM (autonomous), not confirmed")
    expect(row.get_by_test_id("link-confirm")).to_have_count(0)
    expect(row.get_by_test_id("link-reject")).to_have_count(0)
    tracker.assert_no_errors()
