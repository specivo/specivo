"""E2E: the Context panel on the issue page (Context tab) and on the wiki page (Context block).

The issue has a page that documents it (a typed link, written in the database
the way an accepted suggestion stores it), a decision recorded on it, and a
page its description links to. No Celery worker runs here, so the text links
are built with the rebuild command. The panel's rows must come in the order of
the REST context pack for the same reader and budget.
"""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor

import asyncpg
import httpx
import pytest
from playwright.sync_api import BrowserContext, Page, expect

from specivo.testing.e2e_base import create_issue, create_project
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]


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


def _rebuild(project_key: str) -> None:
    result = subprocess.run(
        ["uv", "run", "python", "-m", "specivo.cli.rebuild_links", "--project", project_key],
        capture_output=True,
        text=True,
        env=os.environ.copy(),
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _wiki(api: httpx.Client, key: str, title: str, text: str) -> None:
    resp = api.post(f"/api/v1/projects/{key}/wiki/", json={"title": title, "text": text})
    assert resp.status_code == 201, resp.text


def _documents(project_id: int, slug: str, issue: dict) -> None:
    """A typed link "page documents issue" (the page is the source), written straight into the database."""
    _db_value(
        "INSERT INTO entity_links (source_type, source_wiki_page_id, source_project_id, kind, target_type,"
        " target_issue_id, target_project_id, target_ref, link_type, origin)"
        " SELECT 'wiki_page', p.id, $1, 'typed_link', 'issue', $2, $1, $3, 'documents', 'person'"
        " FROM wiki_pages p JOIN wikis w ON w.id = p.wiki_id WHERE w.project_id = $1 AND p.slug = $4 RETURNING id",
        project_id,
        issue["id"],
        issue["key"],
        slug,
    )


def _pack_refs(api: httpx.Client, ref: str, budget: int = 4000) -> list[str]:
    resp = api.get("/api/v1/context-pack/", params={"ref": ref, "budget_tokens": budget})
    assert resp.status_code == 200, resp.text
    return [item["ref"] for s in resp.json()["sections"] if s["name"] != "passages" for item in s["items"]]


def _pack_ranks(api: httpx.Client, ref: str) -> dict[str, int]:
    data = api.get("/api/v1/context-pack/", params={"ref": ref}).json()
    return {i["ref"]: i["rank"] for s in data["sections"] for i in s["items"] if i["rank"] is not None}


@pytest.fixture
def documented(api_client: httpx.Client) -> dict:
    project = create_project(api_client, prefix="CTX")
    key = project["key"]
    root = create_issue(api_client, key, "Rotate the signing keys", description="Steps in [[Signing notes]].")
    _wiki(api_client, key, "Key rotation runbook", "## Steps\nRotate every quarter.")
    _wiki(api_client, key, "Signing notes", "Keys live in the vault <b>only</b>.")
    _documents(project["id"], "key-rotation-runbook", root)
    resp = api_client.post(
        f"/api/v1/projects/{key}/decisions/",
        json={"title": "Rotate quarterly", "statement": "We rotate the keys every quarter.", "source": root["key"]},
    )
    assert resp.status_code == 201, resp.text
    _rebuild(key)
    return {"key": key, "root": root}


def _open_tab(page: Page, ref: str):
    page.goto(f"/issue/{ref}/")
    page.get_by_test_id("context-tab").click()
    panel = page.get_by_test_id("context-tab-panel")
    expect(panel.get_by_test_id("context-panel")).to_be_visible()
    return panel


def test_the_tab_loads_once_in_the_order_of_the_pack(admin_page: Page, api_client: httpx.Client, documented: dict):
    tracker = ConsoleErrorTracker().attach(admin_page)
    loads: list[str] = []
    admin_page.on("request", lambda r: loads.append(r.url) if "/context/?" in r.url else None)
    key, root = documented["key"], documented["root"]["key"]

    admin_page.goto(f"/issue/{root}/")
    expect(admin_page.get_by_test_id("context-panel")).to_have_count(0)
    panel = _open_tab(admin_page, root)
    rows = panel.get_by_test_id("context-row")
    expected = _pack_refs(api_client, root)
    expect(rows).to_have_count(len(expected))
    assert [rows.nth(i).get_attribute("data-ref") for i in range(rows.count())] == expected
    # Rows follow the sections, as in the pack; the number on each is its rank across them. The documenting
    # page and the decision rank first (1.0 each, ties by ref), the text-linked page after.
    ranks = _pack_ranks(api_client, root)
    by_rank = sorted(ranks, key=lambda ref: ranks[ref])
    assert by_rank == sorted([f"decision:{key}/1", f"wiki:{key}/key-rotation-runbook"]) + [f"wiki:{key}/signing-notes"]
    for ref, rank in ranks.items():
        expect(panel.locator(f'[data-ref="{ref}"] .sp-context-rank')).to_contain_text(str(rank))
    expect(panel).to_contain_text("documents this issue")
    expect(panel).to_contain_text("decided in this issue")
    expect(panel).to_contain_text("Keys live in the vault")
    expect(panel.locator(".sp-context-excerpt b")).to_have_count(0)  # user text never becomes markup

    admin_page.locator(".activity-tab", has_text="Activity").click()
    admin_page.get_by_test_id("context-tab").click()
    admin_page.wait_for_timeout(300)
    assert len(loads) == 1, loads
    tracker.assert_no_errors()


def test_copy_as_text_puts_the_compact_pack_on_the_clipboard(admin_context: BrowserContext, documented: dict):
    admin_context.grant_permissions(["clipboard-read", "clipboard-write"])
    page = admin_context.new_page()
    tracker = ConsoleErrorTracker().attach(page)
    root = documented["root"]["key"]
    panel = _open_tab(page, root)
    panel.get_by_test_id("context-copy").click()
    expect(panel.locator("[data-sp-context-copy-status]")).to_have_text("Copied.")
    copied = page.evaluate("navigator.clipboard.readText()")
    assert copied.startswith(f"Context pack for {root} Rotate the signing keys")
    assert f"wiki:{documented['key']}/key-rotation-runbook" in copied
    tracker.assert_no_errors()
    page.close()


def test_the_tab_works_from_the_keyboard(admin_page: Page, documented: dict):
    root = documented["root"]["key"]
    admin_page.goto(f"/issue/{root}/")
    tab = admin_page.get_by_test_id("context-tab")
    tab.focus()
    admin_page.keyboard.press("Enter")
    panel = admin_page.get_by_test_id("context-tab-panel")
    expect(panel.get_by_test_id("context-panel")).to_be_visible()
    expect(tab).to_have_class(re.compile(r"\bactive\b"))
    assert admin_page.url.endswith("#context")
    copy = panel.get_by_test_id("context-copy")
    copy.focus()
    admin_page.keyboard.press("Tab")
    focused = admin_page.evaluate("document.activeElement.closest('[data-testid=context-row]')?.dataset.ref")
    assert focused is not None


@pytest.fixture
def crowded(api_client: httpx.Client) -> dict:
    """An issue whose description links more long pages than the panel's budget holds."""
    project = create_project(api_client, prefix="CTM")
    key = project["key"]
    long_title = "Notes on the payment ledger and its reconciliation runs " * 4
    names = [f"{long_title.strip()} {n:02d}" for n in range(24)]
    root = create_issue(api_client, key, "Reconcile the ledger", description=" ".join(f"[[{n}]]" for n in names))
    for name in names:
        _wiki(api_client, key, name, "The ledger is reconciled every night against the bank statements. " * 10)
    _rebuild(key)
    return {"key": key, "root": root}


def test_show_more_brings_in_omitted_rows_and_keeps_the_focus(
    admin_page: Page, api_client: httpx.Client, crowded: dict
):
    tracker = ConsoleErrorTracker().attach(admin_page)
    root = crowded["root"]["key"]
    panel = _open_tab(admin_page, root)
    specs = panel.get_by_test_id("context-section-specs")
    before = specs.get_by_test_id("context-row").count()
    assert before == len(_pack_refs(api_client, root))
    more = specs.get_by_test_id("context-show-more")
    expect(more).to_be_visible()
    more.click()
    expect(specs.get_by_test_id("context-row")).not_to_have_count(before)
    after = specs.get_by_test_id("context-row")
    assert after.count() > before
    assert [after.nth(i).get_attribute("data-ref") for i in range(after.count())] == _pack_refs(api_client, root, 8000)
    focused = admin_page.evaluate("document.activeElement.id")
    assert focused == "sp-context-h-specs"
    tracker.assert_no_errors()


def test_the_wiki_page_block_loads_when_opened(admin_page: Page, api_client: httpx.Client, documented: dict):
    tracker = ConsoleErrorTracker().attach(admin_page)
    key = documented["key"]
    admin_page.goto(f"/projects/{key}/wiki/key-rotation-runbook/")
    block = admin_page.get_by_test_id("wiki-context-block")
    expect(block.get_by_test_id("context-panel")).to_have_count(0)
    block.locator("summary").click()
    rows = block.get_by_test_id("context-row")
    expected = _pack_refs(api_client, f"wiki:{key}/key-rotation-runbook")
    expect(rows).to_have_count(len(expected))
    assert documented["root"]["key"] in expected
    expect(block).to_contain_text("documented by this page")  # the page documents the issue
    tracker.assert_no_errors()


def test_kind_icons_stay_visible_in_the_wiki_sidebar_and_on_a_phone(admin_page: Page, documented: dict):
    admin_page.set_viewport_size({"width": 1440, "height": 900})
    admin_page.goto(f"/projects/{documented['key']}/wiki/key-rotation-runbook/")
    block = admin_page.get_by_test_id("wiki-context-block")
    block.locator("summary").click()
    expect(block.locator(".sp-context-icon").first).to_be_visible()

    admin_page.set_viewport_size({"width": 390, "height": 844})
    panel = _open_tab(admin_page, documented["root"]["key"])
    expect(panel.locator(".sp-context-icon").first).to_be_visible()


def test_an_issue_with_no_links_shows_the_empty_state(admin_page: Page, api_client: httpx.Client):
    project = create_project(api_client, prefix="CTE")
    lonely = create_issue(api_client, project["key"], "Nothing points here")
    panel = _open_tab(admin_page, lonely["key"])
    expect(panel.get_by_test_id("context-empty")).to_contain_text("Nothing is linked yet.")
    panel.get_by_test_id("context-add-link").click()
    expect(admin_page.locator(".activity-tab.active")).to_contain_text("Relations")
