"""Conversations from end to end, at each AI level: the same steps with the same results.

- level 0: no embedding model and no AI provider, and any call to either fails the test (``no_ai``);
- level 1: a mock embedding model makes search by meaning work; a call to a language model still fails;
- level 2: the project's provider answers too, through ``httpx.MockTransport``.

A journey does its steps over REST and adds what a level brings where it belongs. Messages have written dates, so the
clock of every sweep, report and search is given.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.search import PassageChunk
from specivo.core.config import get_settings
from specivo.models.notification import Notification
from specivo.services import chat_request_reminders, conversation_embeddings, conversation_retention
from specivo.services.request_suggestion_run import suggest
from specivo.testing.no_ai import AiGuard, install_guard, remove_ai_configuration
from tests.integration.chat_people_world import CLIENT, map_to
from tests.integration.concept_helpers import give_provider
from tests.integration.conversation_search_world import found, redact, refs, vectors_of
from tests.integration.erasure_world import account, erase, tables_holding
from tests.integration.history_world import SUPERGROUP, connected, imported, said
from tests.integration.ingest_world import START, conversation_of, prepare, results, sent, stored
from tests.integration.meeting_world import World, call, forget_audit_throttle
from tests.integration.request_world import (
    act,
    build_request_world,
    client_says,
    configure,
    in_chat,
    listed,
    staff_says,
    with_staff,
)
from tests.integration.suggestion_world import answers, decide_signed_in, waiting
from tests.integration.vector_storage import add_model

pytestmark = [
    pytest.mark.vector_storage,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.serial,
]

SINCE = "2026-12-01"
WORD = "lighthouse"


@dataclass
class Ai:
    """The level of a journey, and the guard that saw every forbidden call."""

    level: int
    guard: AiGuard

    async def follow(self, db: AsyncSession) -> None:
        """What the embedding task does after a change; without a model it finds nothing to do."""
        made = await conversation_embeddings.embed_missing(db)
        assert self.level or made == 0

    async def assert_found(self, client: AsyncClient, world: World, words: str, expected: set[str]) -> None:
        """*words* find *expected* by keyword and in the default search; by meaning too where there is a model."""
        for mode in ("keyword", "hybrid", *(("semantic",) if self.level else ())):
            if mode == "keyword" or expected:
                got = await refs(client, world, "author", words, mode=mode, scope="chats", date_from=SINCE)
                assert expected <= got if expected else got == set(), mode
        outside = await found(client, world, "member", words, mode="hybrid", date_from=SINCE)
        assert (outside["items"], outside["total_count"]) == ([], 0)


@pytest.fixture(params=[0, 1, 2], ids=["no-ai", "embeddings", "embeddings-and-llm"])
async def ai(request: pytest.FixtureRequest, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Any:
    await remove_ai_configuration(db_session)
    guard = AiGuard()
    if request.param == 0:
        guard = install_guard(monkeypatch)
    else:
        await add_model(
            db_session, name="journey", provider="mock", model_name="journey-384", dimensions=384, is_default=True
        )
    if request.param == 1:
        monkeypatch.setattr("specivo.services.llm_client.OpenAICompatibleClient.__init__", guard.refuse("LLM"))
    yield Ai(request.param, guard)
    guard.assert_none()


@pytest.fixture
async def world(db_session: AsyncSession, ai: Ai) -> World:
    await forget_audit_throttle()
    world = await build_request_world(db_session, "CJY")
    if ai.level == 2:
        await give_provider(db_session, world.project)
    return world


async def _read(client: AsyncClient, db: AsyncSession, world: World, source: dict, tail: str = "passages/") -> Any:
    resp = await call(client, world, "author", "GET", await in_chat(db, world, source, tail))
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _ref(db: AsyncSession, world: World, source: dict, number: int) -> str:
    chat = await conversation_of(db, source)
    assert chat is not None
    return f"chat:{world.project.key}/{chat.number}#p{number}"


async def test_a_client_asks_and_is_answered(
    client: AsyncClient, db_session: AsyncSession, world: World, ai: Ai
) -> None:
    """Connect a chat, record it, say who is who; a question is reminded of, becomes an issue, and is answered."""
    source = await with_staff(client, db_session, world)
    await sent(client, world, source, client_says("q1", 1, text=f"The {WORD} lamp is out, can you look?"))
    mapped = await map_to(client, db_session, world, source, CLIENT, external_name="Dana Wong")
    assert mapped.status_code == 200, mapped.text
    [asked] = await listed(client, world)
    assert (asked["status"], asked["requester"]) == ("open", "Dana Wong")

    assert await chat_request_reminders.sweep(db_session, START + timedelta(days=2)) == 1
    [reminder] = await db_session.scalars(select(Notification).where(Notification.kind == "conversation"))
    assert (reminder.user_id, reminder.reason) == (world.user("author").id, "request_overdue")

    made = await act(client, world, "author", asked, "issue", subject="Lamp is out", tracker_id=world.tracker_id)
    assert made.status_code == 201 and made.json()["request"]["status"] == "linked", made.text
    quotes = await call(
        client, world, "author", "GET", f"/api/v1/issues/{made.json()['issue_ref']}/conversation-quotes/"
    )
    assert WORD in quotes.text and "Dana Wong" in quotes.text

    second = client_says("q2", 10, text="And when is the next boat?", thread="boats")
    await sent(client, world, source, second, staff_says("s1", 11, text="At noon.", thread="boats"))
    assert sorted(r["status"] for r in await listed(client, world)) == ["answered", "linked"]

    await ai.follow(db_session)
    await ai.assert_found(client, world, WORD, {await _ref(db_session, world, source, 1)})
    if ai.level == 2:
        await _a_model_suggests(client, db_session, world, source)

    url = f"/api/v1/projects/{world.project.key}/reports/conversation-requests/?from=2026-12-01&to=2026-12-31"
    total = (await call(client, world, "author", "GET", url)).json()["total"]
    suggested = 1 if ai.level == 2 else 0
    assert (total["linked"], total["answered"], total["open"]) == (1, 1, suggested)


async def _a_model_suggests(client: AsyncClient, db: AsyncSession, world: World, source: dict) -> None:
    """Where only marked messages are requests, the project's model finds one; a person agrees."""
    await configure(client, world, conversation_request_rule="marked_only")
    await sent(client, world, source, client_says("q3", 20, text="Could you send the invoice?", thread="invoice"))
    chat = await conversation_of(db, source)
    assert chat is not None
    provider = answers({"passage_numbers": [4], "quote": "send the invoice"})
    result = await suggest(db, chat.id, world.user("author").id, client=provider.client())
    assert (result.status, result.suggested) == ("done", 1)
    [suggestion] = await waiting(client, db, world, source)
    decided = await decide_signed_in(client, db, world, source, suggestion["id"], "accept")
    assert decided.status_code == 200 and decided.json()["request"]["status"] == "open", decided.text


async def test_the_source_edits_and_deletes(
    client: AsyncClient, db_session: AsyncSession, world: World, ai: Ai
) -> None:
    source = await with_staff(client, db_session, world)
    await sent(
        client, world, source, client_says("m1", 1, text=f"The {WORD} is dark"), client_says("m2", 90, text="Hm")
    )
    await ai.follow(db_session)
    edited = client_says("m1", 1, text="The harbour is dark", version=1)
    assert results(await sent(client, world, source, edited)) == ["updated"]
    await ai.follow(db_session)
    first, second = (await _read(client, db_session, world, source))["items"]
    assert (first["text"], second["text"]) == ("The harbour is dark", "Hm")
    assert WORD in str(await _read(client, db_session, world, source, "revisions/"))
    await ai.assert_found(client, world, WORD, set())
    await ai.assert_found(client, world, "harbour", {await _ref(db_session, world, source, 1)})

    assert results(await sent(client, world, source, {"type": "delete", "external_id": "m1"})) == ["updated"]
    assert (await _read(client, db_session, world, source))["items"][0]["text"] == "[deleted]"
    # Not the single words: the audit log keeps what somebody searched for.
    for text in (f"{WORD} is dark", "harbour is dark"):
        assert await tables_holding(db_session, text) == [], text
    await ai.assert_found(client, world, "harbour", set())


async def test_words_are_hidden(client: AsyncClient, db_session: AsyncSession, world: World, ai: Ai) -> None:
    source = await with_staff(client, db_session, world)
    await sent(client, world, source, client_says("m1", 1, text=f"The {WORD} code is on the door, can you change it?"))
    await ai.follow(db_session)
    chat = await conversation_of(db_session, source)
    assert chat is not None
    old = list(await db_session.scalars(select(PassageChunk.id).where(PassageChunk.conversation_id == chat.id)))
    assert await vectors_of(db_session, old) == (1 if ai.level else 0)

    [row] = await stored(db_session, source)
    await redact(client, world, await in_chat(db_session, world, source, "passages/1/redact/"), row, WORD)
    assert await vectors_of(db_session, old) == 0, "the vector waited for the embedding task"
    await ai.follow(db_session)
    await ai.assert_found(client, world, WORD, set())
    await ai.assert_found(client, world, "door", {await _ref(db_session, world, source, 1)})
    if ai.level == 2:
        provider = answers()
        await suggest(db_session, chat.id, world.user("author").id, client=provider.client())
        assert "code is on the door" in provider.prompt and WORD not in str(provider.bodies)


async def test_older_history_is_imported(client: AsyncClient, db_session: AsyncSession, world: World, ai: Ai) -> None:
    await prepare(db_session)
    source = await connected(client, world)
    await imported(client, world, source, said(1, f"The {WORD} was painted"), said(2, "In white"))
    await ai.follow(db_session)
    chat = await conversation_of(db_session, source, SUPERGROUP)
    assert chat is not None
    got = await refs(client, world, "author", WORD, scope="chats", date_from=SINCE, mode="hybrid")
    assert f"chat:{world.project.key}/{chat.number}#p1" in got
    assert await listed(client, world) == [], "history opens no requests"


async def test_retention_deletes_what_is_past_it(
    client: AsyncClient, db_session: AsyncSession, world: World, ai: Ai, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "conversation_retention_chat_months", 24)
    source = await with_staff(client, db_session, world)
    await sent(client, world, source, client_says("m1", 1, text=f"The {WORD} is dark"))
    await ai.follow(db_session)
    result = await conversation_retention.run_and_audit(db_session, datetime(2029, 2, 10, 3, 20, tzinfo=UTC))
    assert not result.failures
    assert (await _read(client, db_session, world, source))["items"] == []
    assert await listed(client, world) == []
    assert await tables_holding(db_session, WORD) == []
    await ai.assert_found(client, world, WORD, set())


async def test_a_person_is_erased(client: AsyncClient, db_session: AsyncSession, world: World, ai: Ai) -> None:
    source = await with_staff(client, db_session, world)
    asked = client_says("m1", 1, text=f"The {WORD} is dark")
    asked["sender"]["display_name"] = "Priya Shah"
    await sent(client, world, source, asked, staff_says("s1", 2, text="We are on it"))
    await ai.follow(db_session)
    done = await erase(client, db_session, world, accounts=[account(source, CLIENT)])
    assert (done["status"], done["error"]) == ("done", None)
    texts = [item["text"] for item in (await _read(client, db_session, world, source))["items"]]
    assert texts == ["[erased]", "We are on it"]
    for words in (WORD, "Priya Shah"):
        assert await tables_holding(db_session, words) == [], words
    await ai.follow(db_session)
    await ai.assert_found(client, world, WORD, set())
