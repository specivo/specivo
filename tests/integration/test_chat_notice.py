"""The notice gate: nothing is recorded in a chat before its people were told, and only that.

Every refusal counts the passages: an answer of 422 alone would not show that
nothing was stored. ``serial``: a message needs the chat partitions.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.notice import NoticeText
from specivo.conversations.models.passage import Speaker
from specivo.conversations.models.source import Source
from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.no_ai import AiGuard
from tests.integration.chat_world import chat, chats
from tests.integration.ingest_world import (
    SOURCES,
    START,
    build_ingest_world,
    chat_url,
    connect,
    conversation_of,
    create_source,
    message,
    prepare,
    results,
    send,
    sent,
    stored,
)
from tests.integration.meeting_world import World, call, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

TEXTS = "/api/v1/admin/conversations/notice-texts/"


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_ingest_world(db_session, "CNO")


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    """A connected chat that has to be told; the first English text of an administrator is version 2."""
    made = await create_source(client, world, settings={"require_notice": True})
    await connect(client, world, made)
    await prepare(db_session)
    await _publish(client, db_session, world)
    return made


async def _publish(
    client: AsyncClient, db: AsyncSession, world: World, text: str = "We record this chat.", language: str = "en"
) -> int:
    resp = await call(client, world, "admin", "POST", TEXTS, json={"language": language, "text": text})
    assert resp.status_code == 201, resp.text
    # The times of the tests are in the past; a notice cannot be older than its text.
    await db.execute(update(NoticeText).values(created_at=START - timedelta(days=1)))
    await db.commit()
    return resp.json()["version"]


def notice(minute: int = 0, external_id: str = "n1", *, version: int = 2, pinned: bool = True, **fields: Any) -> dict:
    return {
        "type": "notice",
        "external_id": external_id,
        "occurred_at": (START + timedelta(minutes=minute)).isoformat(),
        "language": "en",
        "version": version,
        "pinned": pinned,
        **fields,
    }


def joined(minute: int, who: str) -> dict:
    at = (START + timedelta(minutes=minute)).isoformat()
    return {"type": "member", "occurred_at": at, "sender": {"external_user_id": who}, "action": "joined"}


async def _texts(db: AsyncSession, source: dict) -> list[str]:
    return [row.text for row in await stored(db, source)]


async def _shown(client: AsyncClient, db: AsyncSession, world: World, source: dict) -> dict:
    """The notice as a member of the chat, the list and the bot see it: the same everywhere."""
    row = await conversation_of(db, source)
    assert row is not None
    one = await call(client, world, "author", "GET", chat(world, row.number))
    many = await call(client, world, "author", "GET", chats(world))
    bots = await call(client, world, "bot", "GET", f"{SOURCES}{source['id']}/chats/")
    listed = next(item for item in many.json()["items"] if item["number"] == row.number)
    assert one.json()["notice"] == listed["notice"] == bots.json()["items"][0]["notice"]
    return one.json()["notice"]


async def _require(client: AsyncClient, world: World, source: dict, required: bool) -> None:
    url = f"{SOURCES}{source['id']}/"
    version = (await call(client, world, "admin", "GET", url)).json()["lock_version"]
    body = {"lock_version": version, "settings": {"require_notice": required}}
    assert (await call(client, world, "admin", "PATCH", url, json=body)).status_code == 200


async def _events(db: AsyncSession, event: str) -> list[dict]:
    rows = await db.scalars(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == event).order_by(SecurityAuditLog.id)
    )
    return [row.details for row in rows]


async def test_nothing_is_stored_before_the_notice_and_everything_after_it(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    for batch in ([message("1")], [joined(1, "777")], [], ["nonsense"]):
        refused = await send(client, world, source, *batch)
        assert (refused.status_code, refused.json()["errors"][0]["code"]) == (422, "notice_required")
    assert await stored(db_session, source) == []
    chat_row = await conversation_of(db_session, source)
    assert chat_row is not None and chat_row.ingest_totals == {}
    assert await db_session.scalar(select(Speaker.id).where(Speaker.conversation_id == chat_row.id)) is None
    [refusal] = await _events(db_session, "conversation_ingest_refused")
    assert refusal["code"] == "notice_required"

    assert results(await sent(client, world, source, notice())) == ["updated"]
    assert results(await sent(client, world, source, message("1", minute=1))) == ["stored"]
    assert results(await sent(client, world, source, message("2", minute=2), joined(2, "777"))) == ["stored", "updated"]
    assert await _texts(db_session, source) == ["Message 1", "Message 2"]


async def test_what_was_written_before_anybody_was_told_is_never_recorded(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    rows = await sent(
        client, world, source, message("1", minute=1), message("2", minute=5), joined(1, "777"), notice(5)
    )
    assert results(rows) == ["dropped", "stored", "dropped", "updated"]
    assert [row["reason"] for row in rows] == ["before_notice", None, "before_notice", None]
    # Late, as old history or as an edit: it stays out.
    for late in (message("1", minute=1), message("1", minute=1, version=9)):
        assert results(await sent(client, world, source, late, mode="backfill")) == ["dropped"]
    assert await _texts(db_session, source) == ["Message 2"]


async def test_a_later_notice_does_not_shut_out_what_came_after_the_first(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await sent(client, world, source, notice(1))
    await sent(client, world, source, notice(10, "n2"))
    assert results(await sent(client, world, source, message("1", minute=5))) == ["stored"]
    # An earlier notice that is reported late counts for what people knew, not as the chat's notice.
    assert results(await sent(client, world, source, message("0", minute=0))) == ["dropped"]
    assert results(await sent(client, world, source, notice(-5, "n0"), message("0", minute=0))) == ["stale", "stored"]
    row = await conversation_of(db_session, source)
    assert row is not None and row.notice_external_id == "n2"
    # What is recorded starts earlier now, and the audit says so though the chat's notice is the same.
    last = (await _events(db_session, "conversation_notice_posted"))[-1]
    assert last["first_notice_at"] == (START - timedelta(minutes=5)).isoformat()
    assert [r["posted_at"] for r in last["reported"]] == [last["first_notice_at"]]


async def test_a_notice_cannot_be_older_than_its_text(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    """Else one wrong time would let in years of messages nobody was told about."""
    await sent(client, world, source, notice(5))
    rows = await sent(client, world, source, notice(-60 * 24 * 365, "n0"), message("1", minute=1), mode="backfill")
    assert results(rows) == ["invalid", "dropped"]
    assert rows[0]["errors"][0]["field"] == "occurred_at"
    assert await stored(db_session, source) == []


async def test_a_chat_is_first_told_the_current_text(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    newest = await _publish(client, db_session, world, "We record this chat, and more.")
    rows = await sent(client, world, source, notice(version=newest - 1), message("1", minute=1))
    assert results(rows) == ["invalid", "paused"]
    rows = await sent(client, world, source, notice(version=newest), message("1", minute=1))
    assert results(rows) == ["updated", "stored"]


async def test_a_text_no_bot_can_have_got_opens_nothing(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    unfilled = await _publish(client, db_session, world, "Recorded by [organisation].")
    assert results(await sent(client, world, source, notice(version=unfilled))) == ["invalid"]
    assert (await send(client, world, source, message("1", minute=1))).status_code == 422


@pytest.mark.parametrize("stored_settings", [False, True])
async def test_a_source_that_says_nothing_requires_a_notice(
    client: AsyncClient, world: World, db_session: AsyncSession, stored_settings: bool
) -> None:
    body = {"kind": "telegram", "name": "Quiet", "service_account_id": world.user("bot").id}
    made = (await call(client, world, "admin", "POST", SOURCES, json=body)).json()
    if not stored_settings:  # as a row that names no setting at all
        await db_session.execute(update(Source).where(Source.id == made["id"]).values(settings={}))
        await db_session.commit()
    await connect(client, world, made)
    refused = await send(client, world, made, message("1"))
    assert (refused.status_code, refused.json()["errors"][0]["code"]) == (422, "notice_required")


async def test_deletions_pass_while_the_chat_waits_for_its_notice(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await _require(client, world, source, False)
    await sent(client, world, source, message("1"), message("2", minute=1))
    await _require(client, world, source, True)
    gone = {"type": "delete", "external_id": "1"}
    rows = await sent(client, world, source, message("2", "Changed", minute=1, version=1), gone, message("3", minute=2))
    assert results(rows) == ["paused", "updated", "paused"]
    assert {row["reason"] for row in rows if row["result"] == "paused"} == {"notice_required"}
    assert await _texts(db_session, source) == ["[deleted]", "Message 2"]


async def test_a_chat_connected_before_there_were_notices(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    """It keeps what it has, waits for a notice, and then takes edits of the old messages, but no other old ones."""
    await _require(client, world, source, False)
    await sent(client, world, source, message("1"))
    await _require(client, world, source, True)
    assert (await send(client, world, source, message("2", minute=1))).status_code == 422
    assert (await _shown(client, db_session, world, source))["state"] == "none"
    assert await _texts(db_session, source) == ["Message 1"]
    old = {"type": "reaction", "external_id": "1", "occurred_at": START.isoformat(), "emoji": "+1", "action": "add"}
    events = [
        notice(5),
        message("1", "Edited", version=1),
        message("2", minute=1),
        message("3", minute=6),
        {**old, "sender": {"external_user_id": "888", "display_name": "Kai Moon"}},
    ]
    rows = await sent(client, world, source, *events)
    assert results(rows) == ["updated", "updated", "dropped", "stored", "dropped"]
    assert await db_session.scalar(select(Speaker.id).where(Speaker.external_user_id == "888")) is None
    assert await _texts(db_session, source) == ["Edited", "Message 3"]


async def test_without_the_setting_messages_are_stored_and_the_state_is_none(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await _require(client, world, source, False)
    assert results(await sent(client, world, source, message("1"))) == ["stored"]
    none = {"state": "none", "language": None, "version": None, "posted_at": None}
    assert await _shown(client, db_session, world, source) == none
    # A notice may still be posted, and shuts nothing out.
    rows = await sent(client, world, source, notice(5), message("2", minute=1))
    assert results(rows) == ["updated", "stored"]


async def test_posted_pinned_and_unpinned(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    before = await conversation_of(db_session, source)
    assert before is not None
    version, changed_at = before.lock_version, before.updated_at
    states = []
    for pinned, result in ((False, "updated"), (True, "updated"), (True, "duplicate"), (False, "updated")):
        assert results(await sent(client, world, source, notice(pinned=pinned))) == [result]
        states.append((await _shown(client, db_session, world, source))["state"])
    assert states == ["posted", "pinned", "pinned", "posted"]
    assert results(await sent(client, world, source, message("1", minute=1))) == ["stored"]  # posted is enough
    after = await conversation_of(db_session, source)
    assert after is not None and (after.lock_version, after.updated_at) == (version, changed_at)
    rows = await _events(db_session, "conversation_notice_posted")
    assert [row["pinned"] for row in rows] == [False, True]  # within a minute only the first switch of the pin
    assert rows[0]["posted_at"] == rows[0]["first_notice_at"] == START.isoformat()
    assert (rows[0]["language"], rows[0]["version"], rows[0]["autonomous"]) == ("en", 2, True)


async def test_a_new_text_makes_the_chats_of_its_language_out_of_date_and_stops_none(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await _publish(client, db_session, world, "แชตนี้มีการบันทึก", "th")
    await connect(client, world, source, chat_id="-7")
    await sent(client, world, source, notice())
    thai = {"events": [notice(language="th", version=1)]}
    assert (await call(client, world, "bot", "POST", chat_url(source, "events/", "-7"), json=thai)).status_code == 200
    newest = await _publish(client, db_session, world, "We record this chat, and more.")
    listed = (await call(client, world, "bot", "GET", f"{SOURCES}{source['id']}/chats/")).json()["items"]
    assert [item["notice"]["state"] for item in listed] == ["out_of_date", "pinned"]
    assert results(await sent(client, world, source, message("1", minute=1))) == ["stored"]
    await sent(client, world, source, notice(3, "n2", version=newest))
    shown = (await call(client, world, "bot", "GET", f"{SOURCES}{source['id']}/chats/")).json()["items"][0]["notice"]
    assert (shown["state"], shown["version"]) == ("pinned", newest)
    assert results(await sent(client, world, source, message("2", minute=2))) == ["stored"]


async def test_a_notice_nobody_wrote_opens_nothing(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    wrong = [notice(version=99), notice(language="th"), notice(pinned="yes"), notice(60 * 24 * 365 * 5)]
    for event in wrong[:2]:
        rows = await sent(client, world, source, event, message("1", minute=1))
        assert results(rows) == ["invalid", "paused"]
        assert (rows[0]["errors"][0]["field"], rows[1]["reason"]) == ("version", "notice_required")
    for bad, name in ((wrong[2], "pinned"), (notice(language="pt-BR"), "language")):  # the bot reads why
        rows = await sent(client, world, source, bad, message("1", minute=1))
        assert results(rows) == ["invalid", "paused"]
        assert rows[0]["errors"][0]["field"] == name
    assert results(await sent(client, world, source, wrong[3])) == ["invalid"]
    assert await stored(db_session, source) == []


async def test_a_paused_chat_takes_no_notice(client: AsyncClient, world: World, source: dict) -> None:
    url = f"{SOURCES}{source['id']}/"
    version = (await call(client, world, "admin", "GET", url)).json()["lock_version"]
    await call(client, world, "admin", "PATCH", url, json={"lock_version": version, "status": "paused"})
    refused = await send(client, world, source, notice())
    assert (refused.status_code, refused.json()["errors"][0]["code"]) == (409, "source_paused")
    gone = {"type": "delete", "external_id": "1"}
    rows = await sent(client, world, source, notice(), gone, message("2", minute=1))
    assert [(row["result"], row["reason"]) for row in rows] == [
        ("paused", "source_paused"),
        ("stored", None),
        ("paused", "source_paused"),
    ]


async def test_the_notice_is_shown_only_to_who_may_open_the_chat(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await sent(client, world, source, notice())
    row = await conversation_of(db_session, source)
    assert row is not None
    assert (await call(client, world, "author", "GET", chat(world, row.number))).json()["notice"]["state"] == "pinned"
    for who in ("manager", "member", "outsider"):
        assert (await call(client, world, who, "GET", chat(world, row.number))).status_code == 404, who


async def test_a_bot_that_works_for_a_person(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    """The person's right counts for the notice too, and the audit names them."""
    made = await create_source(client, world, "bot_for_author", settings={"require_notice": True})
    await connect(client, world, made, "bot_for_author")
    await prepare(db_session)
    version = await _publish(client, db_session, world)
    rows = await sent(client, world, made, notice(version=version), message("1", minute=1), bot="bot_for_author")
    assert results(rows) == ["updated", "stored"]
    [row] = await _events(db_session, "conversation_notice_posted")
    assert row["on_behalf_of"] == world.user("author").id
    assert (await send(client, world, made, notice(), bot="bot_for_member")).status_code == 404
