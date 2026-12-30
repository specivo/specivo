"""The search page: its tabs for meetings and chats, their counts, and the note about the last 12 months."""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers
from tests.integration.conversation_search_world import meeting_with, open_chat, said, write
from tests.integration.ingest_world import build_ingest_world
from tests.integration.meeting_world import World, add_issue, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

WORD = "harbour"
SAM = {"external_user_id": "777", "display_name": "Sam Lee"}
NOTE = 'data-testid="search-window"'


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_ingest_world(db_session, "CSW")


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    return await open_chat(client, db_session, world)


async def _tabs(client: AsyncClient, world: World, who: str, **params: str) -> tuple[dict[str, str], str]:
    """The text of each tab of the search page, and the page."""
    headers = await browser_headers(client, world.user(who).login)
    resp = await client.get("/search/", params={"q": WORD, "mode": "keyword", **params}, headers=headers)
    assert resp.status_code == 200, resp.text
    found = re.findall(r'class="scope-tab[^>]*data-value="(\w+)".*?</span>\s*(.*?)\s*</button>', resp.text, re.S)
    return dict(found), resp.text


@pytest.mark.parametrize("mode", ["keyword", "hybrid"])
async def test_the_page_has_tabs_for_meetings_and_chats(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, mode: str
) -> None:
    await meeting_with(client, world, ("Alex", f"{WORD} plan"))
    await write(client, world, source, said("1", f"{WORD} one"), said("2", f"{WORD} two", sender=SAM, minute=1))
    await add_issue(db_session, world, f"{WORD} issue")

    tabs, page = await _tabs(client, world, "author", mode=mode)
    counts = {name: tabs[name] for name in ("all", "issues", "meetings", "chats")}
    assert counts == {"all": "All (4)", "issues": "Issues (1)", "meetings": "Meetings (1)", "chats": "Chats (2)"}
    assert NOTE in page
    # A tab says nothing of what the search did not look for; a zero would be false.
    tabs, page = await _tabs(client, world, "author", mode=mode, scope="meetings")
    assert (tabs["meetings"], tabs["chats"], tabs["all"], tabs["issues"]) == ("Meetings (1)", "Chats", "All", "Issues")
    assert page.count("result-type-passage") == 1 and NOTE in page
    tabs, page = await _tabs(client, world, "author", mode=mode, scope="chats")
    assert (tabs["chats"], tabs["meetings"]) == ("Chats (2)", "Meetings")
    assert page.count("result-type-passage") == 2
    tabs, page = await _tabs(client, world, "author", mode=mode, scope="issues")
    assert (tabs["issues"], tabs["meetings"], tabs["all"]) == ("Issues (1)", "Meetings", "All")
    assert NOTE not in page
    # Somebody else counts only what they may open.
    tabs, _page = await _tabs(client, world, "member", mode=mode)
    assert (tabs["meetings"], tabs["chats"]) == ("Meetings (1)", "Chats (0)")


async def test_a_tag_or_field_filter_leaves_the_meetings_tab(client: AsyncClient, world: World, source: dict) -> None:
    for params in ({"tag": "blue"}, {"mf": "area", "mv": "sea"}):
        tabs, page = await _tabs(client, world, "author", scope="meetings", **params)
        assert 'name="scope" value="all"' in page
        assert NOTE not in page
        assert (tabs["meetings"], tabs["chats"]) == ("Meetings", "Chats"), params
