"""E2E: the agent session page of a long session (100 subagents), at desktop and phone width.

- The issue filters (Issues, Subagents, AI usage, "By issue") are as tall as their field: no empty gap
  between a filter and the table it filters.
- A filter's suggestions open right under its field and list at most five issues; typing narrows them.
- The thread filter of "In Specivo" shows 20 chips and a "Show more" that loads 20 more; a chosen
  subagent past the shown chips keeps its chip.

The session comes from reporter data (usage entries and work activity) and MCP steps on one
connection, written straight into the database and turned into the read model by the same rebuild
the background task runs.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import unique_key
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]

SUBAGENTS = 100
#: Issues the subagents work on: more than the five suggestions a filter shows.
ISSUES = 7


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


async def seed_long_session(db: Any, prefix: str, subagents: int = SUBAGENTS) -> dict[str, Any]:
    """One client session of the agent with *subagents* subagents, one after another, each with one step.

    Over one declared MCP connection: the main thread lists issues, then each subagent works on
    one of the issues (round robin) and updates it. Returns the project key, the main row's id
    and the world (``TreeWorld``).
    """
    from sqlalchemy import select

    from specivo.core.utils import utcnow
    from specivo.models.agent_session import AgentSession
    from specivo.models.agent_work_activity import AgentWorkActivity
    from specivo.models.agent_work_session import AgentWorkSession
    from specivo.models.ai_usage_entry import AiUsageEntry
    from specivo.services.agent_work_session_service import AgentWorkSessionService
    from specivo.services.api_key_service import ApiKeyService
    from specivo.services.security_audit_service import bounded_log
    from tests.integration.agent_tree_world import build_tree_world

    w = await build_tree_world(db, prefix, issues=ISSUES + 1)
    now = utcnow().replace(microsecond=0)
    span = 3 * subagents + 20
    external = f"{prefix.lower()}-long"

    def ago(minutes: float) -> datetime:
        return now - timedelta(minutes=minutes)

    key, _raw = await ApiKeyService().create_key(session=db, user_id=w.agent.id, name=f"{prefix.lower()}-long")
    window = AgentSession(
        api_key_id=key.id,
        user_id=w.agent.id,
        client_type="mcp",
        client_name="claude-code",
        client_version="2.1.0",
        connection_hash=hashlib.sha256(external.encode()).hexdigest(),
        external_session_id=external,
        started_at=ago(span),
        last_activity_at=ago(1),
        tool_call_count=subagents + 1,
    )
    db.add(window)
    await db.flush()
    day = now.date()
    entries = [
        AiUsageEntry(
            project_id=issue.project_id,
            issue_id=issue.id,
            user_id=w.agent.id,
            reporter_user_id=w.agent.id,
            source="manual",
            attribution_method="explicit",
            tool_slug="claude-code",
            provider="testlab",
            model="lab-model-1",
            usage_date=day,
            started_at=ago(span),
            ended_at=ago(1),
            request_count=1,
            input=1000,
            output=100,
            cost_type="api",
            priced_at=datetime(day.year, day.month, day.day, tzinfo=UTC),
            marginal_amount=Decimal("0.25"),
            marginal_currency="USD",
            api_equivalent_amount=Decimal("0.25"),
            api_equivalent_currency="USD",
            cost_basis="calculated",
            external_session_id=external,
        )
        for issue in w.issues[:ISSUES]
    ]
    db.add_all(entries)
    await db.flush()

    def activity(entry: AiUsageEntry, thread: str | None, start: float, end: float, agent_type: str | None):
        kind = "subagent" if thread else "main"
        return AgentWorkActivity(
            user_id=entry.user_id,
            reporter_user_id=entry.reporter_user_id,
            idempotency_key=hashlib.sha256(f"{entry.id}|{thread}|{kind}".encode()).hexdigest(),
            usage_entry_id=entry.id,
            tool_slug=entry.tool_slug,
            external_session_id=external,
            thread=thread or "m",
            thread_kind=kind,
            usage_date=entry.usage_date,
            level="names" if agent_type else "counts",
            activity_version=1,
            categories={"mcp": {"count": 1, "seconds": 30}},
            timeline=[[_iso(ago(start)), _iso(ago(end)), "mcp"]],
            details={"agent_type": agent_type} if agent_type else {},
            files_changed=0,
        )

    def step(minutes: float, tool: str, issue_ref: str | None = None) -> None:
        details: dict[str, Any] = {"tool": tool, "source": "mcp"}
        if issue_ref:
            details["issue_ref"] = issue_ref
        db.add(
            bounded_log(
                {
                    "event_type": "resource_access",
                    "user_id": w.agent.id,
                    "project_id": w.p.id,
                    "agent_session_id": window.id,
                    "details": details,
                    "created_at": ago(minutes),
                }
            )
        )

    rows = [activity(entries[0], None, span, span - 10, None)]
    step(span - 5, "list_issues")
    types = ("code-reviewer", "test-writer", "doc-writer", "explorer")
    for n in range(subagents):
        start = span - 15 - 3 * n
        entry = entries[n % ISSUES]
        thread = hashlib.sha256(f"{prefix}-thread-{n}".encode()).hexdigest()[:32]
        rows.append(activity(entry, thread, start, start - 2, types[n % len(types)]))
        step(start - 1, "update_issue", w.issues[n % ISSUES].display_key)
    db.add_all(rows)
    await db.flush()
    await AgentWorkSessionService().rebuild(db, w.agent.id, external)
    await db.commit()
    main = (
        await db.execute(
            select(AgentWorkSession).where(
                AgentWorkSession.user_id == w.agent.id,
                AgentWorkSession.external_session_id == external,
                AgentWorkSession.thread.is_(None),
            )
        )
    ).scalar_one()
    return {"key": w.p.key, "main": main.id, "issue": w.issues[3].display_key, "world": w}


def _seed(prefix: str) -> dict[str, Any]:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    async def _run() -> dict[str, Any]:
        engine = create_async_engine(os.environ["DATABASE_URL"])
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                found = await seed_long_session(db, prefix)
                return {k: v for k, v in found.items() if k != "world"}
        finally:
            await engine.dispose()

    # pytest-playwright runs an event loop of its own; use a fresh one elsewhere.
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _run()).result()


@pytest.fixture(scope="module")
def long_session(e2e_server: str) -> dict[str, Any]:
    return _seed(unique_key("ASL")[:8])


@pytest.fixture(params=["desktop", "mobile"])
def sized_page(request: pytest.FixtureRequest, admin_page: Page) -> Page:
    admin_page.set_viewport_size(
        {"width": 1280, "height": 800} if request.param == "desktop" else {"width": 375, "height": 812}
    )
    return admin_page


def _box(page: Page, locator: Any) -> dict[str, float]:
    box = locator.bounding_box()
    assert box is not None
    return box


def test_issue_filters_take_no_more_room_than_their_field(sized_page: Page, long_session: dict) -> None:
    page = sized_page
    tracker = ConsoleErrorTracker().attach(page)
    page.goto(f"/projects/{long_session['key']}/agent-sessions/{long_session['main']}/")
    filters = page.locator("form.sp-as-filter")
    expect(filters.first).to_be_visible()
    # Issues, Subagents and AI usage on the page; "By issue" once that view is open.
    assert filters.count() >= 3
    for n in range(filters.count()):
        form = filters.nth(n)
        field = _box(page, form.get_by_role("combobox"))
        below = _box(page, form.locator("xpath=following-sibling::*[1]"))
        # The normal spacing under a filter row (--sp-space-sm), never the reserved gap of a closed list.
        gap = below["y"] - (field["y"] + field["height"])
        assert 0 <= gap <= 16, f"filter {n}: {gap}px between the field and the table"
    tracker.assert_no_errors()


def test_suggestions_open_under_the_field_and_show_at_most_five(sized_page: Page, long_session: dict) -> None:
    page = sized_page
    tracker = ConsoleErrorTracker().attach(page)
    page.goto(f"/projects/{long_session['key']}/agent-sessions/{long_session['main']}/")
    for testid in ("as-issues", "as-subagents-section"):
        section = page.get_by_test_id(testid)
        field = section.get_by_role("combobox", name="Issue")
        field.click()
        options = section.get_by_role("option")
        expect(options).to_have_count(5)
        expect(section.get_by_test_id("combo-narrow-hint")).to_be_visible()
        menu = _box(page, section.get_by_role("listbox"))
        input_box = _box(page, field)
        assert 0 <= menu["y"] - (input_box["y"] + input_box["height"]) <= 8, "the list is detached from its field"
        assert abs(menu["x"] - input_box["x"]) <= 2
        field.fill(long_session["issue"])
        expect(options).to_have_count(1)
        expect(section.get_by_test_id("combo-narrow-hint")).to_be_hidden()
        field.press("Escape")
        field.press("Escape")
    tracker.assert_no_errors()


def test_thread_filter_shows_twenty_chips_and_loads_more(sized_page: Page, long_session: dict) -> None:
    page = sized_page
    tracker = ConsoleErrorTracker().attach(page)
    url = f"/projects/{long_session['key']}/agent-sessions/{long_session['main']}/"
    page.goto(url)
    chips = page.get_by_test_id("as-thread-option")
    more = page.get_by_test_id("as-thread-more")
    expect(chips).to_have_count(20)
    expect(chips.nth(2)).to_have_attribute("data-thread", "unassigned")
    expect(more).to_contain_text("Show 20 more subagents")
    expect(more).to_contain_text(f"({SUBAGENTS - 17} not shown)")

    more.click()
    expect(chips).to_have_count(40)
    # The focus moves to the first chip loaded, and the URL keeps the longer row.
    first_new = chips.nth(20)
    expect(first_new).to_be_focused()
    expect(page).to_have_url(re.compile(r"threads=37"))
    # Picking a chip of the second batch keeps the row as long.
    picked = first_new.get_attribute("data-thread")
    first_new.click()
    expect(page.locator(f'[data-testid="as-thread-option"][data-thread="{picked}"]')).to_have_attribute(
        "aria-current", "true"
    )
    expect(chips).to_have_count(40)

    while more.count():
        more.click()
        page.wait_for_load_state("networkidle")
    expect(chips).to_have_count(3 + SUBAGENTS)
    last = chips.last.get_attribute("data-thread")

    # A chosen subagent past the first chips keeps its chip, marked as chosen.
    page.goto(f"{url}?thread={last}")
    expect(chips).to_have_count(21)
    chosen = page.locator(f'[data-testid="as-thread-option"][data-thread="{last}"]')
    expect(chosen).to_have_attribute("aria-current", "true")
    expect(chosen).to_have_class(re.compile("sp-as-thread-option--on"))
    expect(page.get_by_test_id("as-timeline-row")).to_have_count(1)
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 2")
    tracker.assert_no_errors()
