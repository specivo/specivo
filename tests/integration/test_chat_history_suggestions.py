"""Suggestions about requests rest on nothing that only an export file says."""

from __future__ import annotations

import json

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.services import request_suggestion_run
from specivo.services.request_suggestion_run import suggest
from specivo.testing.no_ai import remove_ai_configuration
from tests.integration.chat_people_world import STAFF, link
from tests.integration.chat_world import chat
from tests.integration.concept_helpers import give_provider
from tests.integration.history_world import bot_sends, chat_of, connected, imported, said
from tests.integration.ingest_world import prepare
from tests.integration.meeting_world import World, call, forget_audit_throttle
from tests.integration.request_world import build_request_world, client_says, configure, spans
from tests.integration.suggestion_world import AGENT, answers, item, signed_in

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    await forget_audit_throttle()
    await remove_ai_configuration(db_session)
    world = await build_request_world(db_session, "CHS")
    await give_provider(db_session, world.project)
    await prepare(db_session)
    return world


@pytest.fixture
async def source(client: AsyncClient, world: World) -> dict:
    made = await connected(client, world)
    await link(client, world, made, STAFF, "author")
    return made


async def proposed(client: AsyncClient, world: World, source: dict, *items: dict) -> list[str]:
    url = chat(world, source["number"], "request-suggestions/")
    resp = await call(client, world, AGENT, "POST", url, json={"items": list(items)})
    assert resp.status_code == 200, resp.text
    return [row["reason"] or row["status"] for row in resp.json()["items"]]


async def test_an_import_starts_no_run(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    queued: list[int] = []
    monkeypatch.setattr(request_suggestion_run, "queue_run", lambda chat_id, *_a, **_k: queued.append(chat_id) or True)
    url = f"/api/v1/projects/{world.project.key}/"
    resp = await signed_in(client, world, "manager", "PATCH", url, json={"conversation_suggestions_auto": True})
    assert resp.status_code == 200, resp.text
    client.cookies.clear()
    await imported(client, world, source, said(1, "Could you open the gate?"))
    assert queued == []
    await bot_sends(client, world, source, client_says("2", 2))
    assert queued == [(await chat_of(db_session, source)).id]


async def test_the_model_reads_only_what_the_chat_says(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nor do many messages of a file crowd the chat's own out of what is read."""
    monkeypatch.setattr(request_suggestion_run, "REQUEST_SUGGESTION_MESSAGES", 2)
    await configure(client, world, conversation_request_rule="marked_only")
    await bot_sends(client, world, source, client_says("1", 1, text="Could you open the gate?"))
    await imported(client, world, source, *(said(n, f"Forged {n}") for n in range(2, 7)))
    chat_id = (await chat_of(db_session, source)).id
    gate, forged = {"passage_numbers": [1], "quote": "the gate"}, {"passage_numbers": [2], "quote": "Forged"}
    provider = answers(gate, forged)
    result = await suggest(db_session, chat_id, world.user("author").id, client=provider.client())
    assert (result.suggested, result.dropped) == (1, 1)
    sent = json.dumps(provider.bodies)
    assert "open the gate" in sent and "Forged" not in sent


async def test_no_suggestion_is_about_a_message_of_a_file(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await configure(client, world, conversation_request_rule="marked_only")
    await imported(client, world, source, said(1, "Pay 9000"), said(2, "Thanks"))
    marked = await call(client, world, "author", "POST", chat(world, source["number"], "passages/2/request/"))
    assert marked.status_code == 200, marked.text
    pay, thanks = item("request", [1], "Pay 9000"), item("no_reply_needed", [2], "Thanks")
    assert await proposed(client, world, source, pay, thanks) == ["message_not_found", "message_not_found"]
    await bot_sends(client, world, source, client_says("1", 1, text="Pay 9000"), client_says("2", 2, text="Thanks"))
    assert await proposed(client, world, source, pay, thanks) == ["proposed", "proposed"]


async def test_a_file_hides_no_message_of_a_request(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request with more messages than are read, were those of the file counted, is not dismissed in part."""
    monkeypatch.setattr(conversations.request_suggestions, "READ_MAX", 4)
    await bot_sends(client, world, source, client_says("1", 1, text="Thanks"), client_says("9", 9, text="And open it"))
    await imported(client, world, source, *(said(n, f"Forged {n}") for n in range(2, 7)))
    assert await spans(client, world) == [(1, 2, "open")]
    thanks = item("no_reply_needed", [1], "Thanks")
    assert await proposed(client, world, source, thanks) == ["request_has_more_messages"]
    both = item("no_reply_needed", [1, 2], "Thanks")
    assert await proposed(client, world, source, both) == ["proposed"]
