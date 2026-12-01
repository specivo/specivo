"""E2E: a project's agent sessions, parents with their subagents, and the session pages, at the ADR-0005 viewports.

The sessions come from the agent sessions read model, built from reporter data
(usage entries and work activity of one client session with twelve subagents)
by the same rebuild the background task runs. The data is written straight
into the database, because the browser suite has no reporter.
"""

from __future__ import annotations

import asyncio
import os
import re
from concurrent.futures import ThreadPoolExecutor

import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import unique_key
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]

SUBAGENTS = 12


def _seed(prefix: str) -> dict:
    """Projects, accounts and one client session with twelve subagents on six issues, committed."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from tests.integration.agent_tree_world import build_tree_world, client_session, thread_id

    async def _run() -> dict:
        engine = create_async_engine(os.environ["DATABASE_URL"])
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                w = await build_tree_world(db, prefix, issues=7)
                built = await client_session(
                    db,
                    w,
                    f"{prefix.lower()}-run",
                    main_issues=[w.issues[0]],
                    subagents=[(thread_id(n), w.issues[n % 6]) for n in range(SUBAGENTS)],
                )
                return {
                    "key": w.p.key,
                    "parent": built.main.id,
                    "child": built.subagents[thread_id(0)].id,
                    "issue": w.issues[2].display_key,
                }
        finally:
            await engine.dispose()

    # pytest-playwright runs an event loop of its own; use a fresh one elsewhere.
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _run()).result()


@pytest.fixture
def tree(e2e_server: str) -> dict:
    return _seed(unique_key("ASE")[:8])


def _no_horizontal_overflow(page: Page) -> bool:
    return bool(page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 2"))


def test_expand_collapse_and_filter_by_issue(admin_page: Page, tree: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    key = tree["key"]
    admin_page.goto(f"/projects/{key}/issues/")
    admin_page.locator(".sidebar").get_by_role("link", name="Agent sessions").click()
    expect(admin_page).to_have_url(re.compile(rf"/projects/{key}/agent-sessions/$"))

    group = admin_page.locator(f'tbody[data-group-id="{tree["parent"]}"]')
    children = group.get_by_test_id("as-child")
    expect(children).to_have_count(SUBAGENTS)
    expect(children.locator("visible=true")).to_have_count(5)
    more = group.get_by_test_id("as-show-more")
    expect(more).to_contain_text(f"Show {SUBAGENTS - 5} more subagents")
    more.click()
    expect(children.locator("visible=true")).to_have_count(SUBAGENTS)
    expect(more).to_be_hidden()

    toggle = group.get_by_test_id("as-toggle")
    expect(toggle).to_have_attribute("aria-expanded", "true")
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(children.locator("visible=true")).to_have_count(0)
    expect(admin_page).to_have_url(re.compile(rf"#folded={tree['parent']}$"))
    # The folded state lives in the URL hash: a reload keeps it.
    admin_page.reload()
    expect(group.get_by_test_id("as-toggle")).to_have_attribute("aria-expanded", "false")
    group.get_by_test_id("as-toggle").click()
    expect(children.locator("visible=true")).to_have_count(5)

    admin_page.locator("#as-issue").fill(tree["issue"])
    admin_page.get_by_role("button", name="Filter").click()
    expect(admin_page).to_have_url(re.compile(rf"issue={tree['issue']}"))
    matched = admin_page.locator("tr.sp-asl-matched")
    expect(matched).to_have_count(2)
    expect(matched.first).to_be_visible()
    others = admin_page.get_by_test_id("as-show-others")
    expect(others).to_contain_text(f"{SUBAGENTS - 2} other subagents")
    others.click()
    expect(admin_page.get_by_test_id("as-child").locator("visible=true")).to_have_count(SUBAGENTS)
    tracker.assert_no_errors()


def test_open_a_parent_go_to_a_subagent_and_back(admin_page: Page, tree: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    key = tree["key"]
    admin_page.goto(f"/projects/{key}/agent-sessions/")
    admin_page.locator(f'tr[data-session-id="{tree["parent"]}"]').get_by_test_id("as-open").click()
    expect(admin_page).to_have_url(re.compile(rf"/agent-sessions/{tree['parent']}/$"))
    expect(admin_page.get_by_test_id("as-subagent-row")).to_have_count(SUBAGENTS)
    expect(admin_page.get_by_test_id("as-issue-row")).to_have_count(6)

    admin_page.locator(f'tr[data-session-id="{tree["child"]}"]').get_by_test_id("as-subagent-link").click()
    expect(admin_page).to_have_url(re.compile(rf"/agent-sessions/{tree['child']}/$"))
    expect(admin_page.get_by_test_id("as-header")).to_contain_text("Subagent of")
    expect(admin_page.get_by_test_id("as-usage-in-parent")).to_be_visible()
    admin_page.get_by_test_id("as-parent-link").click()
    expect(admin_page).to_have_url(re.compile(rf"/agent-sessions/{tree['parent']}/$"))
    tracker.assert_no_errors()


def test_filter_sections_by_issue_in_place_and_go_back(admin_page: Page, tree: dict) -> None:
    tracker = ConsoleErrorTracker().attach(admin_page)
    key = tree["key"]
    admin_page.goto(f"/projects/{key}/agent-sessions/{tree['parent']}/")
    subagents = admin_page.get_by_test_id("as-subagents-section")
    expect(subagents.get_by_test_id("as-subagent-row")).to_have_count(SUBAGENTS)

    field = subagents.get_by_role("combobox", name="Issue")
    field.fill(tree["issue"])
    # The suggestions are the session's issues; typing narrows them to one, Enter picks it.
    expect(subagents.get_by_role("option")).to_have_count(1)
    expect(subagents.get_by_role("option")).to_contain_text(tree["issue"])
    field.press("Enter")
    # The section loads in place, and the URL keeps the filter.
    expect(subagents.get_by_test_id("as-subagent-row")).to_have_count(2)
    expect(subagents.get_by_test_id("as-subagents-filter-chip")).to_contain_text(tree["issue"])
    expect(admin_page).to_have_url(re.compile(rf"subagents_issue={tree['issue']}"))
    expect(admin_page.get_by_test_id("as-issue-row")).to_have_count(6)

    issues = admin_page.get_by_test_id("as-issues")
    issue_field = issues.get_by_role("combobox", name="Issue")
    issue_field.fill(tree["issue"])
    expect(issues.get_by_role("option")).to_have_count(1)
    issue_field.press("Enter")
    expect(issues.get_by_test_id("as-issue-row")).to_have_count(1)
    expect(admin_page).to_have_url(re.compile(rf"issues_issue={tree['issue']}"))
    expect(admin_page).to_have_url(re.compile(rf"subagents_issue={tree['issue']}"))

    # Back: the page is loaded again from the URL before the Issues filter.
    admin_page.go_back()
    expect(admin_page).not_to_have_url(re.compile("issues_issue="))
    expect(admin_page.get_by_test_id("as-issue-row")).to_have_count(6)
    expect(admin_page.get_by_test_id("as-subagent-row")).to_have_count(2)

    admin_page.get_by_test_id("as-subagents-filter-clear").click()
    expect(admin_page.get_by_test_id("as-subagent-row")).to_have_count(SUBAGENTS)
    expect(admin_page).not_to_have_url(re.compile("subagents_issue="))
    tracker.assert_no_errors()


@pytest.mark.parametrize("path", ["", "{parent}/", "{child}/"], ids=["list", "parent", "subagent"])
def test_pages_fit_every_viewport(responsive_page: Page, viewport_name: str, tree: dict, path: str) -> None:
    key = tree["key"]
    responsive_page.goto(f"/projects/{key}/agent-sessions/{path.format(**tree)}")
    expect(responsive_page.get_by_test_id("as-header" if path else "as-table")).to_be_visible()
    if not path:
        header = responsive_page.locator(".sp-asl-table thead")
        children = responsive_page.locator(f'tbody[data-group-id="{tree["parent"]}"]').get_by_test_id("as-child")
        if viewport_name in ("mobile", "tablet"):
            # ADR-0005, below 768px: cards, three subagents before "Show more".
            expect(header).to_be_hidden()
            expect(children.locator("visible=true")).to_have_count(3)
        else:
            expect(header).to_be_visible()
            expect(children.locator("visible=true")).to_have_count(5)
    assert _no_horizontal_overflow(responsive_page), f"horizontal overflow at {viewport_name}"
