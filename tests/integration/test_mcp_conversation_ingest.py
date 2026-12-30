"""Storing messages over MCP, as the bot of a chat: once, and only by the source's own account."""

from __future__ import annotations

import json
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Passage
from specivo.core.config import get_settings
from specivo.core.redis import get_redis
from specivo.mcp.register.conversations import specivo_ingest_messages
from specivo.models.member import Member
from specivo.models.role import Role
from specivo.services.permission_service import clear_role_cache
from specivo.testing.no_ai import AiGuard
from tests.integration.chat_people_world import SECOND_CHAT, start
from tests.integration.ingest_world import (
    CHAT_ID,
    build_ingest_world,
    connect,
    create_source,
    message,
    prepare,
    sent,
    stored,
)
from tests.integration.mcp_meeting_world import (
    audit_rows,
    call,
    refused_fresh,
    use_test_session,  # noqa: F401
)
from tests.integration.meeting_world import World, forget_audit_throttle

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_ingest_world(db_session, "MCI")


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    source = await start(client, db_session, world)
    # A refused call rolls the shared session back to here.
    await db_session.commit()
    return source


def _arguments(source: dict, *events: Any, **changed: Any) -> dict[str, Any]:
    return {"source": source["id"], "external_chat_id": CHAT_ID, "events": list(events), **changed}


async def test_the_same_call_twice_stores_once(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    events = [message("m1", "Hello"), message("m2", "World", minute=1), {"type": "message", "external_id": "m3"}]
    first = json.loads(await call(world, "bot", specivo_ingest_messages, **_arguments(source, *events)))
    assert first["ref"] == "chat:MCI/1"
    assert [(r["result"], r.get("number")) for r in first["results"]] == [
        ("stored", 1),
        ("stored", 2),
        ("invalid", None),
    ]
    assert first["results"][2]["errors"]
    again = json.loads(await call(world, "bot", specivo_ingest_messages, **_arguments(source, *events)))
    assert [r["result"] for r in again["results"]] == ["duplicate", "duplicate", "invalid"]
    assert [p.text for p in await stored(db_session, source)] == ["Hello", "World"]
    # The same results as over REST.
    assert [r["result"] for r in await sent(client, world, source, *events)] == ["duplicate", "duplicate", "invalid"]
    rows = await audit_rows(db_session, world.user("bot").id, "resource_access")
    assert [(r.details["tool"], r.details["events"]) for r in rows] == [("ingest_messages", 3)] * 2
    assert rows[0].project_id == world.project.id and "Hello" not in str(rows[0].details)


async def test_only_the_sources_own_account(world: World, db_session: AsyncSession, source: dict) -> None:
    for who in ("stranger_bot", "author", "manager", "admin", "outsider"):
        arguments = _arguments(source, message("m1", "Hello"))
        answer = await refused_fresh(db_session, world, who, specivo_ingest_messages, **arguments)
        missing = await refused_fresh(
            db_session, world, who, specivo_ingest_messages, **{**arguments, "source": source["id"] + 1000}
        )
        assert answer == missing and "Source not found" in answer, who
    assert await stored(db_session, source) == []


async def test_without_the_permission(world: World, db_session: AsyncSession, source: dict) -> None:
    viewer = await db_session.scalar(select(Role).where(Role.name == "MCI Bot"))
    assert viewer is not None
    viewer.permissions = []
    await db_session.commit()
    clear_role_cache(db_session)
    answer = await refused_fresh(
        db_session, world, "bot", specivo_ingest_messages, **_arguments(source, message("m1", "Hello"))
    )
    assert "permission" in answer.lower()
    assert await stored(db_session, source) == []


async def test_a_bot_that_works_for_a_person(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    """``author`` may send messages, so their bot may; once they may not, neither may it."""
    await prepare(db_session)
    source = await create_source(client, world, "bot_for_author")
    await connect(client, world, source, "bot_for_author", SECOND_CHAT)
    arguments = _arguments(source, message("m1", "Hello"), external_chat_id=SECOND_CHAT)
    assert "stored" in await call(world, "bot_for_author", specivo_ingest_messages, **arguments)
    [row] = await audit_rows(db_session, world.user("bot_for_author").id, "resource_access")
    assert row.details["on_behalf_of"] == world.user("author").id
    member = await db_session.scalar(
        select(Member).where(Member.user_id == world.user("author").id, Member.project_id == world.project.id)
    )
    await db_session.delete(member)
    await db_session.commit()
    clear_role_cache(db_session)
    arguments["events"] = [message("m2", "Later")]
    answer = await refused_fresh(db_session, world, "bot_for_author", specivo_ingest_messages, **arguments)
    assert "The person this agent works for may not make this change" in answer
    assert list(await db_session.scalars(select(Passage.text).where(Passage.text.in_(("Hello", "Later"))))) == ["Hello"]


async def test_the_size_is_counted_as_over_rest(world: World, db_session: AsyncSession, source: dict) -> None:
    """Thai text of about 540 KB: twice that when each character is escaped."""
    events = [message(f"m{i}", "\u0e01" * 3600, minute=i) for i in range(50)]
    answer = json.loads(await call(world, "bot", specivo_ingest_messages, **_arguments(source, *events)))
    assert {r["result"] for r in answer["results"]} == {"stored"} and len(answer["results"]) == 50


async def test_what_a_call_may_hold(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    deep: dict[str, Any] = {}
    for _level in range(100):
        deep = {"a": deep}
    for changed, words in (
        ({"events": [message(f"m{i}", "x") for i in range(101)]}, "at most 100 events"),
        ({"events": [message("m1", "x" * 1_100_000)]}, "larger than"),
        ({"events": [deep]}, "nested too deeply"),
        ({"external_chat_id": "a\x00b"}, "not a chat's id"),
        ({"external_chat_id": "elsewhere"}, "not connected"),
    ):
        answer = await refused_fresh(db_session, world, "bot", specivo_ingest_messages, **_arguments(source, **changed))
        assert words in answer, words
    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "conversation_ingest_rate_limit_per_minute", 1)
    redis = await get_redis()
    for key in [k async for k in redis.scan_iter("rl:conversation_ingest*")]:
        await redis.delete(key)
    # One limit for both ways: the call over REST spends it.
    await sent(client, world, source, message("m1", "Hello"))
    answer = await refused_fresh(db_session, world, "bot", specivo_ingest_messages, **_arguments(source))
    assert "Too many calls" in answer
