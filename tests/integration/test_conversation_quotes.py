"""Quotes of chats beside those of meetings: REST, the context pack, the MCP lines and the citation check."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import REDACTED_PLACEHOLDER, PassageRedaction
from specivo.mcp.tools.context_pack import _context_pack
from specivo.mcp.tools.links import _get_links, _link_lines
from specivo.services import acting_principal
from specivo.services.conversation_urls import chat_url_of_ref
from specivo.testing.no_ai import AiGuard
from tests.integration.conversation_graph_world import (
    INSIDE,
    OUTSIDE,
    TITLE,
    WORDS,
    Chat,
    assert_silent,
    build_graph_world,
    discussed,
    marked,
)
from tests.integration.ingest_world import sent
from tests.integration.meeting_outcomes_world import meeting
from tests.integration.meeting_world import call, forget_audit_throttle
from tests.integration.passage_link_helpers import link
from tests.integration.request_world import act, listed

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


@pytest.fixture
async def chat(client: AsyncClient, db_session: AsyncSession, no_ai_instance: AiGuard) -> Chat:
    await forget_audit_throttle()
    return await build_graph_world(client, db_session, "CVQ", "Can you look today?")


async def test_quotes_of_chats_for_who_may_open_them(client: AsyncClient, db_session: AsyncSession, chat: Chat) -> None:
    ref = chat.issue_ref(await discussed(client, db_session, chat))
    path = f"/api/v1/issues/{ref}/conversation-quotes/"
    for who in INSIDE:
        body = (await call(client, chat.world, who, "GET", path)).json()
        assert body["total_count"] == 1
        [quote] = body["items"]
        assert (quote["kind"], quote["ref"], quote["title"]) == ("chat", chat.ref, TITLE)
        assert (quote["anchor"], quote["text"], quote["verified"]) == (f"{chat.ref}#p1", WORDS, None)
        [said] = quote["parts"][0]["passages"]
        assert said["said_at"] == quote["at"] and said["speaker"] and said["start_ms"] is None
    for who in OUTSIDE:
        resp = await call(client, chat.world, who, "GET", path)
        assert (resp.status_code, resp.json()["total_count"], resp.json()["items"]) == (200, 0, [])
        assert_silent(resp.text, chat, who)
    assert (await call(client, chat.world, "other_member", "GET", path)).status_code == 404
    # The meetings' own route stays about meetings.
    alone = await call(client, chat.world, "author", "GET", f"/api/v1/issues/{ref}/meeting-quotes/")
    assert alone.json()["total_count"] == 0


async def test_quotes_page_through_both_kinds_newest_first(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    ref = chat.issue_ref(await discussed(client, db_session, chat))
    number = await meeting(client, chat.world, restricted=False)
    made = await link(client, chat.world, "author", number, None, ref, parts=[{"from": 2}])
    assert made.status_code == 201, made.text
    path = f"/api/v1/issues/{ref}/conversation-quotes/"
    whole = (await call(client, chat.world, "author", "GET", path)).json()
    assert whole["total_count"] == 2 and {q["kind"] for q in whole["items"]} == {"chat", "meeting"}
    assert [q["at"] for q in whole["items"]] == sorted((q["at"] for q in whole["items"]), reverse=True)
    pages = [
        (await call(client, chat.world, "author", "GET", path, params={"limit": 1, "offset": o})).json()["items"]
        for o in range(3)
    ]
    assert pages[0] + pages[1] == whole["items"] and pages[2] == []
    outside = (await call(client, chat.world, "member", "GET", path)).json()
    assert outside["total_count"] == 1 and outside["items"][0]["kind"] == "meeting"


async def test_the_context_pack_quotes_the_chat_only_for_who_may_open_it(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    ref = chat.issue_ref(await discussed(client, db_session, chat))

    async def passages(who: str) -> tuple[dict, str]:
        resp = await call(
            client, chat.world, who, "GET", "/api/v1/context-pack/", params={"ref": ref, "budget_tokens": 2000}
        )
        assert resp.status_code == 200, resp.text
        [section] = [s for s in resp.json()["sections"] if s["name"] == "passages"]
        assert resp.json()["used_tokens"] <= 2000
        return section, resp.text

    section, _text = await passages("participant")
    [item] = section["items"]
    assert (item["ref"], item["title"], item["url"]) == (f"{chat.ref}#p1", TITLE, chat_url_of_ref(f"{chat.ref}#p1"))
    assert WORDS in item["excerpt"] and item["why"] == ["discussed_in:discussed"]
    assert item["citation"]["conversation"] == chat.ref and "UTC" in item["citation"]["time"]
    for who in OUTSIDE:
        section, text = await passages(who)
        assert (section["items"], section["omitted"]) == ([], 0)
        assert_silent(text, chat, who)


async def test_the_quote_of_a_requested_issue_weighs_more(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    """A message linked to an issue against a request made into one: 0.7 against 0.8."""
    plain = chat.issue_ref(await discussed(client, db_session, chat, "Other"))
    [request] = await listed(client, chat.world)
    made = await act(client, chat.world, "author", request, "issue", subject="Fix it", tracker_id=chat.world.tracker_id)
    assert made.status_code == 201, made.text
    scores, why = {}, {}
    for ref in (plain, made.json()["issue_ref"]):
        resp = await call(client, chat.world, "author", "GET", "/api/v1/context-pack/", params={"ref": ref})
        [section] = [s for s in resp.json()["sections"] if s["name"] == "passages"]
        [item] = section["items"]
        scores[ref], why[ref] = item["score"], item["why"]
    assert why == {plain: ["discussed_in:discussed"], made.json()["issue_ref"]: ["requested_in:linked"]}
    assert scores[made.json()["issue_ref"]] / scores[plain] == pytest.approx(0.8 / 0.7, rel=0.01)


async def test_mcp_prints_one_conversations_line_and_the_quotes_in_a_block(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    issue = await discussed(client, db_session, chat)
    ref = chat.issue_ref(issue)
    reader = chat.world.user("participant")
    shown = marked("\n".join(await _link_lines(db_session, reader, ("issue", issue.id))))
    [line] = [text for text in shown.outside if text.startswith("Conversations: ")]
    assert chat.ref in line and TITLE in line
    assert all(WORDS not in text and not text.startswith("Meetings:") for text in shown.outside)
    [block] = [b for b in shown.blocks if b.label == "conversation quotes"]
    assert WORDS in "\n".join(block.lines)
    compact = marked(await _get_links(db_session, reader, ref, format="compact"))
    assert any("discussed_in:discussed" in text and "(p1)" in text for text in compact.outside)
    assert all(WORDS not in text for text in compact.outside)
    for who in OUTSIDE:
        outsider = chat.world.user(who)
        with acting_principal.as_account(outsider):
            lines = "\n".join(await _link_lines(db_session, outsider, ("issue", issue.id)))
            outs = [await _get_links(db_session, outsider, ref, format=form) for form in ("json", "compact")]
        for text in (lines, *outs):
            assert_silent(text, chat, who)


async def test_the_citation_check_knows_chats(client: AsyncClient, db_session: AsyncSession, chat: Chat) -> None:
    refs = [chat.ref, f"{chat.ref}#p1", f"{chat.ref}#p99", f"chat:{chat.world.project.key}/99"]

    async def check(who: str) -> list[dict]:
        resp = await call(client, chat.world, who, "POST", "/api/v1/refs/resolve/", json={"refs": refs})
        assert resp.status_code == 200, resp.text
        return resp.json()["items"] if "items" in resp.json() else resp.json()["refs"]

    inside = await check("participant")
    assert [r["visible"] for r in inside] == [True, True, False, False]
    assert inside[0]["url"] == chat_url_of_ref(chat.ref) and inside[0]["updated_at"] is not None
    assert "?at=1#p1" in inside[1]["url"] and inside[1]["url"] == chat_url_of_ref(f"{chat.ref}#p1")
    for who in OUTSIDE:
        found = await check(who)
        assert not any(r["visible"] for r in found)
        assert {**found[0], "ref": ""} == {**found[3], "ref": ""}


async def test_a_message_hidden_under_a_legal_hold_is_quoted_nowhere(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    """Its source deletes a message of a held chat: the text is kept for administrators, and no quote shows it."""
    issue = await discussed(client, db_session, chat)
    ref = chat.issue_ref(issue)
    row = await db_session.get_one(Conversation, chat.id)
    row.legal_hold = True
    await db_session.commit()
    await sent(client, chat.world, chat.source, {"type": "delete", "external_id": "m1"})
    kept = await db_session.scalars(select(PassageRedaction.text).where(PassageRedaction.conversation_id == chat.id))
    assert kept.all() == [WORDS]  # hidden, not purged: the case this test is about

    for who in (*INSIDE, "admin"):
        reader = chat.world.user(who)
        with acting_principal.as_account(reader):
            told = ["\n".join(await _link_lines(db_session, reader, ("issue", issue.id)))]
            told += [await _get_links(db_session, reader, ref, format=form) for form in ("json", "compact")]
            told.append(await _context_pack(db_session, reader, ref, 4000))
        for path, params in (
            ("/api/v1/links/", {"ref": ref}),
            ("/api/v1/links/", {"ref": chat.ref}),
            (f"/api/v1/issues/{ref}/links/", {"depth": 2}),
            ("/api/v1/context-pack/", {"ref": ref}),
            (f"/api/v1/issues/{ref}/conversation-quotes/", {}),
        ):
            resp = await call(client, chat.world, who, "GET", path, params=params)
            assert resp.status_code == 200, (who, path, resp.text)
            told.append(resp.text)
        assert all(WORDS not in text for text in told), who
        if who in INSIDE:
            assert all(REDACTED_PLACEHOLDER in text for text in (told[0], told[3], told[4], *told[7:])), (who, told)
