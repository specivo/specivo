"""Messages of a bot service: once each, whatever is sent twice, late, in reverse or broken.

Counts passages, not only results: a ``duplicate`` that stored a second
passage would pass a check of the answers alone. ``serial``: a first message
needs the chat partitions, whose DDL locks shared tables.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation, MessageKey
from specivo.conversations.models.passage import Speaker
from specivo.conversations.models.source import IngestBatch
from specivo.conversations.services import ingest_hooks
from specivo.core.config import get_settings
from specivo.models.auth import ApiKey
from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.no_ai import AiGuard
from specivo.testing.sql_recorder import recorded_statements
from tests.integration.browser_session import browser_headers
from tests.integration.chat_world import chat, chats
from tests.integration.ingest_world import (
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
from tests.integration.test_conversation_partition_attach import drop_chat_partitions

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_ingest_world(db_session, "CIM")


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    """A connected chat, open to its members only."""
    made = await create_source(client, world)
    await connect(client, world, made)
    await prepare(db_session)
    return made


async def _number(db: AsyncSession, source: dict) -> int:
    row = await conversation_of(db, source)
    assert row is not None
    return row.number


# ---------------------------------------------------------------------------
# Once each, in any order
# ---------------------------------------------------------------------------


async def test_the_same_batch_twice_stores_each_message_once(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    batch = [message(str(n), minute=n) for n in range(1, 6)]
    first = await sent(client, world, source, *batch)
    assert results(first) == ["stored"] * 5
    again = await sent(client, world, source, *batch)
    assert results(again) == ["duplicate"] * 5
    assert [r["number"] for r in again] == [r["number"] for r in first]
    assert len(await stored(db_session, source)) == 5
    # Twice in one batch, too.
    assert results(await sent(client, world, source, message("9"), message("9"))) == ["stored", "duplicate"]
    assert len(await stored(db_session, source)) == 6


async def test_messages_sent_in_reverse_are_read_in_time_order(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    for n in (4, 2):
        await sent(client, world, source, message(str(n), minute=n), message(str(n - 1), minute=n - 1))
    rows = await stored(db_session, source)
    assert [p.external_id for p in rows] == ["1", "2", "3", "4"]
    assert [p.number for p in rows] == [4, 3, 2, 1]

    number = await _number(db_session, source)
    shown = (await call(client, world, "author", "GET", chat(world, number, "passages/"))).json()["items"]
    assert [m["text"] for m in shown] == ["Message 1", "Message 2", "Message 3", "Message 4"]
    row = await conversation_of(db_session, source)
    assert row is not None
    assert row.last_message_at == START + timedelta(minutes=4)  # not the last one to arrive
    assert row.history_starts_at == START + timedelta(minutes=1)


@pytest.mark.parametrize("together", [True, False])
async def test_a_reply_finds_its_message_whichever_comes_first(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, together: bool
) -> None:
    reply = message("2", minute=2, reply_to_external_id="1")
    parent = message("1", minute=1)
    lost = message("3", minute=3, reply_to_external_id="never-sent")
    if together:
        await sent(client, world, source, reply, lost, parent)
    else:
        await sent(client, world, source, reply, lost)
        assert {p.external_id: p.reply_to_number for p in await stored(db_session, source)} == {"2": None, "3": None}
        await sent(client, world, source, parent)
    late = message("4", minute=4, reply_to_external_id="1")
    await sent(client, world, source, late)

    rows = {p.external_id: p for p in await stored(db_session, source)}
    assert rows["2"].reply_to_number == rows["4"].reply_to_number == rows["1"].number
    assert (rows["1"].reply_to_number, rows["3"].reply_to_number) == (None, None)
    number = await _number(db_session, source)
    shown = (await call(client, world, "author", "GET", chat(world, number, "passages/"))).json()["items"]
    assert [(m["is_reply"], m["reply_to_number"]) for m in shown] == [
        (False, None),
        (True, rows["1"].number),
        (True, None),
        (True, rows["1"].number),
    ]


async def test_versions_replace_the_text_only_upwards(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    (first,) = await sent(client, world, source, message("1", "The gate opens at nine."))
    (edit,) = await sent(client, world, source, message("1", "The gate opens at ten.", version=5))
    assert (edit["result"], edit["number"]) == ("updated", first["number"])
    for version, result in ((5, "duplicate"), (4, "stale"), (0, "stale")):
        rows = await sent(client, world, source, message("1", "Something else.", version=version))
        assert results(rows) == [result]
    (row,) = await stored(db_session, source)
    assert (row.text, row.source_version) == ("The gate opens at ten.", 5)


async def test_an_edit_before_its_message_is_the_message(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    assert results(await sent(client, world, source, message("1", "Edited.", version=3))) == ["stored"]
    assert results(await sent(client, world, source, message("1", "First form."))) == ["stale"]
    (row,) = await stored(db_session, source)
    assert row.text == "Edited."


async def test_a_bad_event_leaves_nothing_and_the_others_are_stored(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    far = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    rows = await sent(
        client,
        world,
        source,
        message("1", minute=1),
        {"type": "message", "external_id": "2", "text": "Hidden words"},
        message("3", "  \u200b "),
        message("4", occurred_at=far),
        message("4", occurred_at="2010-01-01T00:00:00+00:00"),
        {"type": "sticker", "external_id": "5"},
        "nonsense",
        message("6", minute=6),
    )
    assert results(rows) == ["stored", *["invalid"] * 6, "stored"]
    assert {e["field"] for e in rows[1]["errors"]} == {"occurred_at"}
    assert [rows[i]["errors"][0]["field"] for i in (2, 3, 4)] == ["text", "occurred_at", "occurred_at"]
    assert "Hidden words" not in str(rows)
    assert [p.external_id for p in await stored(db_session, source)] == ["1", "6"]
    keys = await db_session.scalars(select(MessageKey.external_id).order_by(MessageKey.external_id))
    assert {"2", "3", "4", "5"}.isdisjoint(keys.all())
    # A repaired event is new, not a duplicate.
    assert results(await sent(client, world, source, message("3", "Repaired.", minute=3))) == ["stored"]


async def test_an_event_the_database_refuses_is_undone_alone(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.conversations.services import chat_text

    real = chat_text.clean_and_cut
    # A NUL that got past the clean-up: the server itself refuses the row (SQLSTATE 22021).
    monkeypatch.setattr(chat_text, "clean_and_cut", lambda text: ("a\x00b", False) if text == "poison" else real(text))
    new_sender = {"external_user_id": "777", "display_name": "Kai Moon"}
    rows = await sent(
        client,
        world,
        source,
        message("1", minute=1),
        message("2", "poison", minute=2, sender=new_sender),
        message("3", minute=3, sender=new_sender),
    )
    assert results(rows) == ["stored", "invalid", "stored"]
    saved = await stored(db_session, source)
    assert [(p.external_id, p.number) for p in saved] == [("1", 1), ("3", 2)]  # the number was given back
    speakers = await db_session.scalars(select(Speaker).where(Speaker.external_user_id == "777"))
    assert [s.id for s in speakers] == [saved[1].speaker_id]


async def test_a_fault_of_the_database_is_never_blamed_on_the_message(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """Without the chat partitions nothing can be stored: a 5xx, which the bot repeats, not ``invalid``."""
    source = await create_source(client, world)
    await connect(client, world, source)
    await drop_chat_partitions(db_session)
    with pytest.raises(IntegrityError, match="no partition"):
        await send(client, world, source, message("1"))


@pytest.mark.parametrize("edit_first", [True, False])
async def test_a_message_and_its_edit_give_one_state_in_either_order(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, edit_first: bool
) -> None:
    await sent(client, world, source, message("7"), message("8"))
    first = message("9", "Gate four.", minute=9, reply_to_external_id="8")
    edit = message(
        "9",
        "Gate five.",
        minute=9,
        version=1,
        reply_to_external_id="7",
        text_origin="caption",
        sender={"external_user_id": "502", "display_name": "Kai Moon"},
    )
    for event in (edit, first) if edit_first else (first, edit):
        await sent(client, world, source, event)
    row = (await stored(db_session, source))[-1]
    speaker = await db_session.get(Speaker, row.speaker_id)
    assert speaker is not None
    assert (row.text, row.source_version, row.text_origin) == ("Gate five.", 1, "caption")
    assert (row.reply_to_external_id, row.reply_to_number, speaker.label) == ("7", 1, "Kai Moon")


async def test_a_pause_or_a_revoked_key_while_the_body_arrives_stops_the_batch(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.api.v1 import conversation_sources

    real = conversation_sources.read_body
    changes = [
        (update(Conversation).where(Conversation.source_id == source["id"]).values(status="paused"), 409),
        (update(ApiKey).where(ApiKey.user_id == world.user("bot").id).values(is_active=False), 401),
    ]
    for change, status in changes:

        async def late(request, limit, change=change):  # type: ignore[no-untyped-def]
            body = await real(request, limit)
            await db_session.execute(change)
            await db_session.commit()
            return body

        monkeypatch.setattr(conversation_sources, "read_body", late)
        resp = await send(client, world, source, message("1"))
        assert resp.status_code == status, resp.text
        await db_session.execute(
            update(Conversation).where(Conversation.source_id == source["id"]).values(status="active")
        )
        await db_session.commit()
    assert await stored(db_session, source) == []


async def test_a_batch_costs_a_bounded_number_of_statements(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    async def cost(count: int, start: int) -> int:
        with recorded_statements(db_session) as statements:
            await sent(client, world, source, *[message(str(start + n), minute=n) for n in range(count)])
        return len([s for s in statements if "SAVEPOINT" not in s.upper()])

    await sent(client, world, source, message("0"))
    small, large = await cost(5, 100), await cost(25, 200)
    assert large - small <= 20 * 3  # its number, its key, its passage
    assert await cost(25, 200) < small  # a repeated batch only looks


async def test_a_redacted_message_takes_no_new_text(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await sent(client, world, source, message("1", "The gate code is 7731."))
    number = await _number(db_session, source)
    session = await browser_headers(client, world.user("author").login)
    hidden = await client.post(chat(world, number, "passages/1/redact/"), json={}, headers=session)
    assert hidden.status_code == 200, hidden.text
    (row,) = await sent(client, world, source, message("1", "The gate code is 7731!", version=2))
    assert (row["result"], row["reason"]) == ("dropped", "redacted")
    (kept,) = await stored(db_session, source)
    assert "7731" not in kept.text


async def test_a_message_older_than_the_chat_keeps_is_dropped(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def floor(_session: AsyncSession, _conversation: Conversation) -> datetime:
        return START + timedelta(minutes=5)

    monkeypatch.setattr(ingest_hooks, "_floors", [floor])
    rows = await sent(client, world, source, message("1", minute=4), message("2", minute=5), mode="backfill")
    assert [(r["result"], r["reason"]) for r in rows] == [("dropped", "too_old_for_retention"), ("stored", None)]
    assert [p.external_id for p in await stored(db_session, source)] == ["2"]


async def test_the_hook_hears_what_was_stored_and_updated_and_not_a_repeat(
    client: AsyncClient, world: World, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    heard: list[tuple] = []

    async def new_ones(_session, _conversation, new, mode) -> None:
        heard.append(("new", [m.number for m in new], mode))

    async def changes(_session, _conversation, changed, removed) -> None:
        heard.append(("change", [m.number for m in changed], [m.number for m in removed]))

    monkeypatch.setattr(ingest_hooks, "_after_ingest", [new_ones])
    monkeypatch.setattr(ingest_hooks, "_after_change", [changes])
    await sent(client, world, source, message("1"))
    await sent(client, world, source, message("1"))
    await sent(client, world, source, message("1", "New.", version=1), message("2"), mode="backfill")
    assert heard == [("new", [1], "live"), ("new", [2], "backfill"), ("change", [1], [])]


# ---------------------------------------------------------------------------
# Speakers, long text, limits
# ---------------------------------------------------------------------------


async def test_an_account_is_one_speaker_and_two_may_share_a_name(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    def by(account: str, name: str | None, **more: object) -> dict:
        return {"external_user_id": account, "display_name": name, **more}

    await sent(
        client,
        world,
        source,
        message("1", sender=by("501", "Dana Wong")),
        message("2", sender=by("502", "Dana Wong")),
        message("3", sender=by("501", "Dana W.")),
        message("4", sender=by("503", " \u202e ", username="helper", is_bot=True)),
        message("6", sender=by("66800000000", None)),
        message("5", sender=None, text_origin="system"),
    )
    row = await conversation_of(db_session, source)
    assert row is not None
    speakers = (
        await db_session.execute(
            select(Speaker.external_user_id, Speaker.label, Speaker.is_bot, Speaker.user_id)
            .where(Speaker.conversation_id == row.id)
            .order_by(Speaker.external_user_id)
        )
    ).all()
    assert [tuple(s) for s in speakers] == [
        ("501", "Dana W.", False, None),  # the name sent last
        ("502", "Dana Wong", False, None),
        ("503", "helper", True, None),
        ("66800000000", "Unknown sender", False, None),
    ]


@pytest.mark.parametrize("named_first", [True, False])
async def test_a_name_that_comes_later_is_taken(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, named_first: bool
) -> None:
    nameless = message("1", sender={"external_user_id": "501"})
    named = message("2", sender={"external_user_id": "501", "display_name": "Dana Wong"})
    for event in (named, nameless) if named_first else (nameless, named):
        await sent(client, world, source, event)
    labels = await db_session.execute(
        select(Speaker.label, Speaker.label_normalized).where(Speaker.external_user_id == "501")
    )
    assert [tuple(row) for row in labels.all()] == [("Dana Wong", "dana wong")]


async def test_long_text_is_cut_and_says_so(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    (row,) = await sent(client, world, source, message("1", "a" * 10_050))
    assert (row["result"], row["truncated"]) == ("stored", True)
    (kept,) = await stored(db_session, source)
    assert (len(kept.text), kept.truncated) == (10_000, True)


async def test_the_limits_of_a_call(client: AsyncClient, world: World, source: dict, db_session: AsyncSession) -> None:
    many = await send(client, world, source, *[message(str(n)) for n in range(501)])
    assert (many.status_code, many.json()["errors"][0]["code"]) == (422, "too_many_events")
    large = await send(client, world, source, message("1", "a" * (1024 * 1024)))
    assert (large.status_code, large.json()["errors"][0]["code"]) == (413, "batch_too_large")
    assert await stored(db_session, source) == []


async def test_calls_are_limited_per_source(
    client: AsyncClient, world: World, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.core.redis import get_redis

    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
    monkeypatch.setattr(get_settings(), "conversation_ingest_rate_limit_per_minute", 2)
    redis = await get_redis()

    async def forget() -> None:
        for key in [k async for k in redis.scan_iter("rl:conversation_ingest*")]:
            await redis.delete(key)

    other = await create_source(client, world)
    await forget()
    try:
        assert [(await send(client, world, source)).status_code for _ in range(2)] == [200, 200]
        refused = await send(client, world, source, message("1"))
        assert (refused.status_code, refused.json()["errors"][0]["code"]) == (429, "rate_limit_exceeded")
        assert int(refused.headers["Retry-After"]) >= 1
        # Another source of the same bot has its own budget, and a stranger uses up nobody's.
        assert (await send(client, world, other)).status_code == 404
        assert (await send(client, world, source, bot="stranger_bot")).status_code == 404
    finally:
        await forget()


# ---------------------------------------------------------------------------
# Paused, provenance, on behalf of
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["paused", "archived", "pending"])
async def test_a_conversation_that_is_not_active_takes_no_messages(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, status: str
) -> None:
    row = await conversation_of(db_session, source)
    assert row is not None
    await db_session.execute(update(Conversation).where(Conversation.id == row.id).values(status=status))
    await db_session.commit()
    resp = await send(client, world, source, message("1"))
    code = "conversation_archived" if status == "archived" else "conversation_paused"
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (409, code)
    assert await stored(db_session, source) == []


async def _batch_of(db: AsyncSession, source: dict) -> IngestBatch:
    (passage,) = await stored(db, source)
    batch = await db.scalar(select(IngestBatch).where(IngestBatch.id == passage.ingest_batch_id))
    assert batch is not None
    return batch


async def test_a_message_names_the_key_that_sent_it_and_an_autonomous_bot(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await sent(client, world, source, message("1"), message("1"), "nonsense")
    batch = await _batch_of(db_session, source)
    key_id = await db_session.scalar(select(ApiKey.id).where(ApiKey.user_id == world.user("bot").id))
    assert (batch.api_key_id, batch.autonomous, batch.on_behalf_of_id) == (key_id, True, None)
    assert (batch.events, batch.stored, batch.duplicate, batch.invalid) == (3, 1, 1, 1)


async def test_a_bot_working_for_a_person_records_them(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await create_source(client, world, "bot_for_author")
    await connect(client, world, source, "bot_for_author")
    await prepare(db_session)
    await sent(client, world, source, message("1"), bot="bot_for_author")
    batch = await _batch_of(db_session, source)
    assert (batch.on_behalf_of_id, batch.autonomous) == (world.user("author").id, False)


async def test_a_bot_whose_person_may_not_send_is_refused(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await create_source(client, world, "bot")
    await connect(client, world, source)
    # The source moves to a bot that works for somebody without the permission.
    moved = await call(
        client,
        world,
        "admin",
        "PATCH",
        f"/api/v1/conversation-sources/{source['id']}/",
        json={"lock_version": source["lock_version"], "service_account_id": world.user("bot_for_member").id},
    )
    assert moved.status_code == 200, moved.text
    await prepare(db_session)
    resp = await send(client, world, source, message("1"), bot="bot_for_member")
    assert (resp.status_code, resp.json()["errors"][0]["code"]) == (403, "on_behalf_of_not_permitted")
    assert await stored(db_session, source) == []


async def test_only_who_may_open_the_chat_reads_what_was_sent(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    words = "The berth is number fourteen."
    await sent(client, world, source, message("1", words))
    number = await _number(db_session, source)
    row = await conversation_of(db_session, source)
    assert row is not None
    added = await call(
        client,
        world,
        "author",
        "PUT",
        chat(world, number, "members/"),
        json={
            "lock_version": row.lock_version,
            "members": [
                {"user_id": world.user("author").id, "role": "owner"},
                {"user_id": world.user("member").id},
            ],
        },
    )
    assert added.status_code == 200, added.text
    assert words in (await call(client, world, "member", "GET", chat(world, number, "passages/"))).text
    for who in ("participant", "manager", "other_member", "outsider", "bot"):
        for path in (chat(world, number, "passages/"), chat(world, number), f"{chats(world)}?q=Harbour"):
            resp = await call(client, world, who, "GET", path)
            assert words not in resp.text, who
            assert "Harbour group" not in resp.text, who
            if resp.status_code == 200:
                assert resp.json()["total_count"] == 0, who
            else:
                assert resp.status_code == 404, who
    # Nor does any answer to the bot repeat a message.
    again = await send(client, world, source, message("1", words))
    assert words not in again.text


async def test_ingest_is_audited_once_a_minute_with_the_totals(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    async def rows() -> list[SecurityAuditLog]:
        found = await db_session.scalars(
            select(SecurityAuditLog)
            .where(SecurityAuditLog.event_type == "conversation_ingested")
            .order_by(SecurityAuditLog.id)
        )
        return [r for r in found if r.details["source_id"] == source["id"]]

    await sent(client, world, source, message("1", "The berth is fourteen."))
    await sent(client, world, source, message("2"), message("3"))
    await sent(client, world, source, message("3"))
    assert [r.details["stored"] for r in await rows()] == [1]
    await forget_audit_throttle()
    await sent(client, world, source, message("4"))
    first, second = await rows()
    assert second.details["suppressed"] == 2
    assert second.details["totals"] == {
        "stored": 4,
        "updated": 0,
        "duplicate": 1,
        "stale": 0,
        "invalid": 0,
        "dropped": 0,
    }
    assert first.details["autonomous"] is True
    assert "berth" not in str(first.details)
    assert "Dana" not in str(second.details)


async def test_a_deleted_chat_takes_its_batches_and_can_be_connected_again(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await sent(client, world, source, message("1"))
    row = await conversation_of(db_session, source)
    assert row is not None
    assert (await call(client, world, "admin", "DELETE", chat(world, row.number))).status_code == 204
    left = await db_session.scalar(
        select(func.count()).select_from(IngestBatch).where(IngestBatch.conversation_id == row.id)
    )
    assert left == 0
    assert (await call(client, world, "bot", "PUT", chat_url(source), json={})).status_code == 404
    await connect(client, world, source)
    assert results(await sent(client, world, source, message("1"))) == ["stored"]
