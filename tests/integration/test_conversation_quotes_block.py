"""The Conversations block of an issue and a wiki page: quotes of meetings and chats for who may open them."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.testing.no_ai import AiGuard
from tests.integration.chat_page_world import items
from tests.integration.conversation_graph_world import (
    TITLE,
    WORDS,
    Chat,
    assert_silent,
    build_graph_world,
    discussed,
)
from tests.integration.meeting_outcomes_world import meeting
from tests.integration.meeting_world import call, forget_audit_throttle
from tests.integration.passage_link_helpers import link
from tests.integration.request_page_world import get
from tests.integration.request_world import link_to
from tests.integration.suggestion_world import signed_in

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


@pytest.fixture
async def chat(client: AsyncClient, db_session: AsyncSession, no_ai_instance: AiGuard) -> Chat:
    await forget_audit_throttle()
    return await build_graph_world(client, db_session, "CQB", "Can you look today?")


async def test_an_issue_shows_quotes_of_chats_and_meetings(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    ref = chat.issue_ref(await discussed(client, db_session, chat))
    number = await meeting(client, chat.world, restricted=False)
    made = await link(client, chat.world, "author", number, None, ref, parts=[{"from": 2}])
    assert made.status_code == 201, made.text
    path = f"/partials/issues/{ref}/conversation-quotes/"
    html = (await get(client, chat.world, "author", path)).text
    assert 'data-testid="conversation-quotes-block"' in html
    assert sorted(items(html, "quote-kind")) == ["Chat", "Meeting"]
    assert WORDS in html and TITLE in html
    assert f"/projects/{chat.world.project.key}/conversations/chat/{chat.number}/?at=1#p1" in html
    assert f"/projects/{chat.world.project.key}/meetings/{number}/?play=1#p2" in html
    # Only a transcript can be verified, and nobody says who checked a chat.
    assert html.count('data-testid="quote-unverified"') == 1
    assert "Linked by CQB author" in html
    # One who sees the issue and the meeting, not the chat: a block of the meeting alone.
    outside = (await get(client, chat.world, "member", path)).text
    assert items(outside, "quote-kind") == ["Meeting"] and ">1</span>" in outside
    assert WORDS not in outside and TITLE not in outside


async def test_the_block_is_absent_for_who_sees_the_issue_but_no_quote(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    ref = chat.issue_ref(await discussed(client, db_session, chat))
    for who in ("member", "manager"):
        shown = await get(client, chat.world, who, f"/issue/{ref}/")
        assert shown.status_code == 200 and 'data-testid="conversation-quotes-slot"' in shown.text, who
        # The page itself names the kinds of links of the graph; the words of the chat are not on it.
        assert TITLE not in shown.text and WORDS not in shown.text, who
        answer = await get(client, chat.world, who, f"/partials/issues/{ref}/conversation-quotes/")
        assert (answer.status_code, answer.text) == (200, ""), who
        assert_silent(answer.text, chat, who)


async def test_a_wiki_page_shows_them_too(client: AsyncClient, db_session: AsyncSession, chat: Chat) -> None:
    key = chat.world.project.key
    page = await call(
        client,
        chat.world,
        "manager",
        "POST",
        f"/api/v1/projects/{key}/wiki/",
        json={"title": "Cranes", "slug": "cranes", "text": "How they work"},
    )
    assert page.status_code == 201, page.text
    made = await link_to(client, db_session, chat.world, chat.source, 1, f"wiki:{key}/cranes")
    assert made.status_code == 201, made.text
    path = f"/partials/projects/{key}/wiki/cranes/conversation-quotes/"
    assert WORDS in (await get(client, chat.world, "author", path)).text
    assert (await get(client, chat.world, "member", path)).text == ""


async def test_words_hidden_later_are_not_quoted(client: AsyncClient, db_session: AsyncSession, chat: Chat) -> None:
    ref = chat.issue_ref(await discussed(client, db_session, chat))
    url = f"/api/v1/projects/{chat.world.project.key}/conversations/chat/{chat.number}/passages/1/redact/"
    assert (await signed_in(client, chat.world, "author", "POST", url, json={})).status_code == 200
    html = (await get(client, chat.world, "author", f"/partials/issues/{ref}/conversation-quotes/")).text
    assert WORDS not in html and "[redacted]" in html
