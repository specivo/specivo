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
import os
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from playwright.sync_api import Page, expect

from specivo.testing.e2e_base import unique_key
from tests.e2e.e2e_helpers import ConsoleErrorTracker

pytestmark = [pytest.mark.e2e]

SUBAGENTS = 100


def _seed(prefix: str) -> dict[str, Any]:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from tests.integration.long_agent_session import seed_long_session

    async def _run() -> dict[str, Any]:
        engine = create_async_engine(os.environ["DATABASE_URL"])
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as db:
                found = await seed_long_session(db, prefix, SUBAGENTS)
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
    # The sidebar's partials load after the page and can move the content: open the lists after them.
    page.wait_for_load_state("networkidle")
    for testid in ("as-issues", "as-subagents-section"):
        section = page.get_by_test_id(testid)
        field = section.get_by_role("combobox", name="Issue")
        # Room below the field: near the bottom of the window the list opens above it instead.
        field.evaluate("el => el.scrollIntoView({block: 'center'})")
        field.click()
        # The suggestions only: the section's pager has a page-size select with options too.
        options = section.get_by_role("listbox").get_by_role("option")
        expect(options).to_have_count(5)
        expect(section.get_by_test_id("combo-narrow-hint")).to_be_visible()
        menu = _box(page, section.get_by_role("listbox"))
        input_box = _box(page, field)
        below = menu["y"] - (input_box["y"] + input_box["height"])
        above = input_box["y"] - (menu["y"] + menu["height"])
        # Right under the field, or right above it when the window has no room below (spAnchorMenu flips it).
        assert 0 <= below <= 8 or 0 <= above <= 8, f"the list is detached from its field ({below=}, {above=})"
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
    expect(more).to_have_text(f"Show 20 of {SUBAGENTS - 17} more subagents")

    more.click()
    expect(chips).to_have_count(40)
    # The focus moves to the first chip loaded, and the URL keeps the longer row.
    first_new = chips.nth(20)
    expect(first_new).to_be_focused()
    expect(page).to_have_url(re.compile(r"threads=37"))
    # Picking a chip of the second batch keeps the row as long.
    picked = first_new.get_attribute("data-thread")
    first_new.click()
    picked_chip = page.locator(f'[data-testid="as-thread-option"][data-thread="{picked}"]')
    expect(picked_chip).to_have_attribute("aria-current", "true")
    # The block is swapped, and the focus goes back to the chip just picked.
    expect(picked_chip).to_be_focused()
    expect(chips).to_have_count(40)

    while more.count():
        shown = chips.count()
        more.click()
        expect(chips).not_to_have_count(shown)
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
