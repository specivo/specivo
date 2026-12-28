"""What happens to a chat message after it was sent: edits, deletions, threads, attachments, reactions, members.

A deletion is checked in the tables, not only in what the API answers: the
words must be in no column of ``conv`` and ``public``.

``serial``: storing messages prepares partitions, whose DDL locks shared
tables until the test ends.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation, MessageKey, Thread
from specivo.conversations.models.message import PassageAttachment, PassageReaction
from specivo.conversations.models.passage import (
    PassageRedaction,
    PassageRevision,
    PassageRevisionOriginal,
    Speaker,
)
from specivo.conversations.models.source import IngestBatch, Source
from specivo.conversations.services import ingest_hooks
from specivo.conversations.services.ingest_batch import RESULTS
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.permission_service import clear_role_cache
from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers
from tests.integration.chat_world import chat
from tests.integration.ingest_world import (
    START,
    build_ingest_world,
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
from tests.integration.project_purge_helpers import request_and_purge
from tests.integration.test_conversations_core import _tables_holding

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

#: In a message, its earlier form, its transcript or a file name: never anywhere after a deletion.
#: No hex digits only: the search looks at every table, and the random hash of an API key may hold those.
SECRET = "Q7Z1"
VOICE = {"kind": "voice", "content_type": "audio/ogg", "size": 9000, "duration_ms": 4200, "external_file_id": "f-1"}


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_ingest_world(db_session, "CMC")


async def _source(client: AsyncClient, world: World, db: AsyncSession, **settings: Any) -> dict:
    made = await create_source(client, world, **({"settings": settings} if settings else {}))
    await connect(client, world, made)
    await prepare(db)
    return made


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    """A connected chat whose source deletes for good (the default)."""
    return await _source(client, world, db_session)


@pytest.fixture
async def hiding(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    """A connected chat whose source hides what is deleted."""
    return await _source(client, world, db_session, on_source_delete="hide")


def gone(external_id: str) -> dict:
    return {"type": "delete", "external_id": external_id}


def reaction(external_id: str, action: str = "add", *, minute: int = 1, who: str = "501", emoji: str = "+1") -> dict:
    return {
        "type": "reaction",
        "external_id": external_id,
        "occurred_at": (START + timedelta(minutes=minute)).isoformat(),
        "sender": {"external_user_id": who},
        "emoji": emoji,
        "action": action,
    }


def member(action: str, minute: int, who: str = "501") -> dict:
    at = (START + timedelta(minutes=minute)).isoformat()
    return {"type": "member", "occurred_at": at, "sender": {"external_user_id": who}, "action": action}


async def _url(db: AsyncSession, world: World, source: dict, tail: str) -> str:
    row = await conversation_of(db, source)
    assert row is not None
    return chat(world, row.number, tail)


async def _shown(client: AsyncClient, db: AsyncSession, world: World, source: dict, query: str = "") -> list[dict]:
    resp = await call(client, world, "author", "GET", await _url(db, world, source, f"passages/{query}"))
    assert resp.status_code == 200, resp.text
    return resp.json()["items"]


async def _rows(db: AsyncSession, source: dict, model: type) -> list[Any]:
    row = await conversation_of(db, source)
    assert row is not None
    found = await db.scalars(
        select(model).where(model.conversation_id == row.id).execution_options(populate_existing=True)
    )
    return list(found)


async def _history(db: AsyncSession, source: dict) -> list[PassageRevision]:
    return sorted(await _rows(db, source, PassageRevision), key=lambda r: r.seq)


async def _events(db: AsyncSession, event: str) -> list[SecurityAuditLog]:
    found = await db.scalars(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == event).order_by(SecurityAuditLog.id)
    )
    return list(found)


async def _redact(client: AsyncClient, db: AsyncSession, world: World, source: dict, body: dict) -> None:
    url = await _url(db, world, source, "passages/1/redact/")
    resp = await client.post(url, json=body, headers=await browser_headers(client, world.user("author").login))
    assert resp.status_code == 200, resp.text
    client.cookies.clear()


async def _redact_span(client: AsyncClient, db: AsyncSession, world: World, source: dict, start: int, end: int) -> None:
    (row,) = await stored(db, source)
    await _redact(client, db, world, source, {"start": start, "end": end, "lock_version": row.lock_version})


# ---------------------------------------------------------------------------
# Edits
# ---------------------------------------------------------------------------


async def test_an_edit_shows_the_new_text_and_keeps_one_history_row(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await sent(client, world, source, message("1", "The gate opens at nine."))
    edit = message("1", "The gate opens at ten.", version=5)
    assert results(await sent(client, world, source, edit)) == ["updated"]
    assert results(await sent(client, world, source, edit)) == ["duplicate"]

    (shown,) = await _shown(client, db_session, world, source)
    assert (shown["text"], shown["edited"], shown["deleted"]) == ("The gate opens at ten.", True, False)
    (row,) = await _history(db_session, source)
    assert (row.action, row.old_text, row.new_text) == (
        "edit_text",
        "The gate opens at nine.",
        "The gate opens at ten.",
    )
    assert row.details == {"origin": "source", "source_version": 5, "numbers": [1]}
    assert (row.user_id, row.api_key_id is not None, row.autonomous) == (world.user("bot").id, True, True)
    listed = await call(client, world, "author", "GET", await _url(db_session, world, source, "revisions/"))
    assert "at nine" in listed.text


async def test_an_edit_that_changes_no_words_leaves_no_history(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await sent(client, world, source, message("1"))
    assert results(await sent(client, world, source, message("1", version=1))) == ["updated"]
    assert await _history(db_session, source) == []


@pytest.mark.parametrize("span", [True, False])
async def test_no_edit_reaches_a_message_with_hidden_text(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, span: bool
) -> None:
    text = f"The gate code is {SECRET} tonight."
    await sent(client, world, source, message("1", text))
    (row,) = await stored(db_session, source)
    start = text.index(SECRET)
    body = {"start": start, "end": start + 4, "lock_version": row.lock_version} if span else {}
    await _redact(client, db_session, world, source, body)
    (before,) = await stored(db_session, source)
    placeholder, version = before.text, before.source_version
    assert placeholder == ("The gate code is [redacted] tonight." if span else "[redacted]")
    history = len(await _history(db_session, source))

    for number in (2, 3):
        (row,) = await sent(client, world, source, message("1", f"{text} Really.", version=number))
        assert (row["result"], row["reason"]) == ("dropped", "redacted")
    (after,) = await stored(db_session, source)
    assert (after.text, after.source_version) == (placeholder, version)
    assert len(await _history(db_session, source)) == history
    [event] = await _events(db_session, "conversation_edit_suppressed")  # once a minute for the same messages
    assert event.details["numbers"] == [1]
    assert (event.user_id, event.details["source_id"]) == (world.user("bot").id, source["id"])
    assert SECRET not in str(event.details) and "gate" not in str(event.details)


# ---------------------------------------------------------------------------
# Deletions at the source
# ---------------------------------------------------------------------------


async def _busy_message(client: AsyncClient, world: World, source: dict) -> None:
    """Message 1 with the secret in its first form, its text, its transcript and a file name; an answer; a reaction."""
    files = [{**VOICE, "filename": f"code-{SECRET}.ogg", "text": f"say {SECRET}"}]
    await sent(client, world, source, message("1", f"First {SECRET}", attachments=files))
    topic = {"external_id": "77", "title": f"Then {SECRET}"}  # platforms name a thread after a message
    again = message("1", f"Then {SECRET}", version=1, attachments=files, thread=topic)
    reply = message("2", minute=2, reply_to_external_id="1", thread=topic)
    await sent(client, world, source, again, reply, reaction("1"))


async def test_a_purge_leaves_no_copy_of_the_words_in_any_table(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await _busy_message(client, world, source)
    assert await _tables_holding(db_session, SECRET) == {
        "conv.passages",
        "conv.passage_chunks",
        "conv.passage_revisions",
        "conv.passage_attachments",
    }
    (first, second) = await sent(client, world, source, gone("1"), gone("1"))
    assert (first["result"], first["number"], second["result"]) == ("updated", 1, "duplicate")
    assert await _tables_holding(db_session, SECRET) == set()

    shown, reply = await _shown(client, db_session, world, source)
    assert (shown["number"], shown["text"], shown["deleted"], shown["state"]) == (1, "[deleted]", True, "deleted")
    assert (shown["attachments"], shown["reactions"], shown["speaker"]) == ([], [], "Dana Wong")
    assert (reply["text"], reply["reply_to_number"]) == ("Message 2", 1)
    edit, delete = await _history(db_session, source)
    assert (edit.old_text, edit.new_text) == ("[deleted]", "[deleted]")
    assert (delete.action, delete.old_text, delete.details["origin"]) == ("delete", None, "source")
    listed = await call(client, world, "author", "GET", await _url(db_session, world, source, "revisions/"))
    assert listed.status_code == 200 and SECRET not in listed.text

    (late,) = await sent(client, world, source, message("1", f"Back {SECRET}", version=9))
    assert (late["result"], late["reason"]) == ("dropped", "deleted")
    assert await _tables_holding(db_session, SECRET) == set()
    [event] = await _events(db_session, "conversation_passage_deleted")
    assert event.details["numbers"] == [1]
    assert (event.details["mode"], event.details["origin"], event.details["source_id"]) == (
        "purge",
        "source",
        source["id"],
    )


async def test_a_purge_also_removes_what_a_redaction_kept(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await _busy_message(client, world, source)
    await _redact(client, db_session, world, source, {})
    assert await _tables_holding(db_session, SECRET) == {"conv.passage_redactions", "conv.passage_revision_originals"}

    assert results(await sent(client, world, source, gone("1"))) == ["updated"]

    assert await _tables_holding(db_session, SECRET) == set()
    [red] = await _rows(db_session, source, PassageRedaction)
    assert (red.start, red.end, red.text, red.attachments) == (None, None, None, None)
    assert red.purged_at is not None and red.purged_by_id == world.user("bot").id
    assert await _rows(db_session, source, PassageRevisionOriginal) == []
    admin = await browser_headers(client, world.user("admin").login)
    for tail in ("passages/", "revisions/", "redactions/"):
        resp = await client.get(await _url(db_session, world, source, tail), headers=admin)
        assert resp.status_code == 200 and SECRET not in resp.text, tail


async def test_a_delete_before_its_message_keeps_the_message_out(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    (first, again) = await sent(client, world, source, gone("1"), gone("1"))
    assert (first["result"], first["number"], again["result"]) == ("stored", None, "duplicate")
    (late,) = await sent(client, world, source, message("1", f"Code {SECRET}"))
    assert (late["result"], late["reason"], late["number"]) == ("dropped", "deleted", None)
    assert await stored(db_session, source) == []
    [key] = await _rows(db_session, source, MessageKey)
    assert (key.state, key.passage_id, key.number) == ("deleted", None, None)
    assert await _events(db_session, "conversation_passage_deleted") == []  # nothing was here to delete


async def test_a_message_stored_and_deleted_in_one_batch(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    rows = await sent(client, world, source, message("1", f"Code {SECRET}"), gone("1"))
    assert results(rows) == ["stored", "updated"]
    assert [p.text for p in await stored(db_session, source)] == ["[deleted]"]
    assert await _tables_holding(db_session, SECRET) == set()


async def test_a_hidden_message_is_read_only_by_a_signed_in_administrator(
    client: AsyncClient, world: World, hiding: dict, db_session: AsyncSession
) -> None:
    await _busy_message(client, world, hiding)
    row = await conversation_of(db_session, hiding)
    assert row is not None
    people = [{"user_id": world.user("author").id, "role": "owner"}]
    people += [{"user_id": world.user(who).id} for who in ("participant", "manager")]
    body = {"members": people, "lock_version": row.lock_version}
    put = await call(client, world, "author", "PUT", chat(world, row.number, "members/"), json=body)
    assert put.status_code == 200, put.text

    assert results(await sent(client, world, hiding, gone("1"), gone("1"))) == ["updated", "duplicate"]
    (late,) = await sent(client, world, hiding, message("1", f"Back {SECRET}", version=9))
    assert (late["result"], late["reason"]) == ("dropped", "deleted")

    tails = ("passages/", "revisions/", "redactions/", f"passages/?q={SECRET}")
    for who in ("author", "participant", "manager", "admin"):  # keys, an administrator's included
        for tail in tails:
            resp = await call(client, world, who, "GET", chat(world, row.number, tail))
            assert resp.status_code == 200 and SECRET not in resp.text, (who, tail)
    for who in ("member", "outsider"):
        for tail in tails:
            resp = await call(client, world, who, "GET", chat(world, row.number, tail))
            assert resp.status_code == 404 and SECRET not in resp.text, (who, tail)
    seen = {}
    for who in ("author", "participant", "manager", "admin"):
        headers = await browser_headers(client, world.user(who).login)
        bodies = [(await client.get(chat(world, row.number, tail), headers=headers)).text for tail in tails[:3]]
        seen[who] = [SECRET in text for text in bodies]
        client.cookies.clear()
    # The project's manager is a project administrator, who may read hidden text as an instance administrator may.
    assert seen["author"] == seen["participant"] == [False, False, False]
    assert seen["manager"] == seen["admin"] == [False, True, True]

    shown = (await _shown(client, db_session, world, hiding))[0]
    assert (shown["text"], shown["deleted"]) == ("[redacted]", False)
    assert [(a["filename"], a["text"], a["duration_ms"]) for a in shown["attachments"]] == [
        ("[redacted]", "[redacted]", 4200)
    ]
    [red] = await _rows(db_session, hiding, PassageRedaction)
    assert red.text == f"Then {SECRET}"
    assert red.attachments == [{"position": 1, "filename": f"code-{SECRET}.ogg", "text": f"say {SECRET}"}]
    [event] = await _events(db_session, "conversation_passage_deleted")
    assert event.details["mode"] == "hide" and SECRET not in str(event.details)


async def test_a_message_without_words_is_hidden_too(
    client: AsyncClient, world: World, hiding: dict, db_session: AsyncSession
) -> None:
    await sent(client, world, hiding, message("1", "", attachments=[VOICE]), message("2", "Some words", minute=2))
    url = await _url(db_session, world, hiding, "passages/2/redact/")
    done = await client.post(url, json={}, headers=await browser_headers(client, world.user("author").login))
    assert done.status_code == 200, done.text
    client.cookies.clear()

    # The second one was hidden by a person before: the reason is recorded all the same.
    assert results(await sent(client, world, hiding, gone("1"), gone("2"))) == ["updated", "updated"]
    assert [m["text"] for m in await _shown(client, db_session, world, hiding)] == ["[redacted]", "[redacted]"]
    listed = await call(client, world, "author", "GET", await _url(db_session, world, hiding, "redactions/"))
    reasons = sorted((r["passage_number"], r["reason"] or "") for r in listed.json()["items"])
    assert reasons == [(1, "source_deleted"), (2, ""), (2, "source_deleted")]


async def test_a_transcript_that_comes_after_the_redaction_is_not_shown(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await sent(client, world, source, message("1", "", attachments=[VOICE]))
    await _redact(client, db_session, world, source, {})
    files = [{**VOICE, "text": SECRET}]
    (row,) = await sent(client, world, source, message("1", f"Code {SECRET}", version=1, attachments=files))
    assert (row["result"], row["reason"]) == ("dropped", "redacted")
    assert await _tables_holding(db_session, SECRET) == set()


# ---------------------------------------------------------------------------
# Deletions by a person
# ---------------------------------------------------------------------------


async def test_a_member_with_the_permission_deletes_a_message_for_good(
    client: AsyncClient, world: World, hiding: dict, db_session: AsyncSession
) -> None:
    """Also where the source only hides: a person's delete is always for good."""
    await _busy_message(client, world, hiding)
    row = await conversation_of(db_session, hiding)
    assert row is not None
    people = [{"user_id": world.user("author").id, "role": "owner"}, {"user_id": world.user("member").id}]
    body = {"members": people, "lock_version": row.lock_version}
    put = await call(client, world, "author", "PUT", chat(world, row.number, "members/"), json=body)
    assert put.status_code == 200, put.text
    url = chat(world, row.number, "passages/1/")

    assert (await call(client, world, "member", "DELETE", url)).status_code == 403
    assert (await call(client, world, "participant", "DELETE", url)).status_code == 404
    assert (await call(client, world, "bot", "DELETE", url)).status_code == 404
    assert (await stored(db_session, hiding))[0].text == f"Then {SECRET}"
    assert (await call(client, world, "author", "DELETE", chat(world, row.number, "passages/99/"))).status_code == 404

    assert (await call(client, world, "author", "DELETE", url)).status_code == 200
    assert (await call(client, world, "author", "DELETE", url)).status_code == 200
    assert await _tables_holding(db_session, SECRET) == set()
    (late,) = await sent(client, world, hiding, message("1", f"Back {SECRET}", version=9))
    assert (late["result"], late["reason"]) == ("dropped", "deleted")
    [event] = await _events(db_session, "conversation_passage_deleted")  # the second time changed nothing
    assert (event.user_id, event.details["numbers"]) == (world.user("author").id, [1])
    assert (event.details["mode"], event.details["origin"]) == ("purge", "person")


# ---------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------


async def test_a_thread_groups_its_messages_and_the_main_stream_leaves_them_out(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await sent(
        client,
        world,
        source,
        message("1", minute=1),
        message("2", minute=2, thread={"external_id": "77", "title": "Night watch"}),
        message("3", minute=3, thread={"external_id": "77"}),
        message("4", minute=4, thread={"external_id": "78"}),
    )
    threads = {t.external_thread_id: t for t in await _rows(db_session, source, Thread)}
    assert set(threads) == {"77", "78"}
    in_thread = await _shown(client, db_session, world, source, f"?thread={threads['77'].id}")
    assert [(m["text"], m["thread"]) for m in in_thread] == [
        ("Message 2", {"id": threads["77"].id, "title": None}),
        ("Message 3", {"id": threads["77"].id, "title": None}),
    ]
    assert [m["text"] for m in await _shown(client, db_session, world, source, "?main=true")] == ["Message 1"]
    assert len(await _shown(client, db_session, world, source)) == 4


#: A word no log line has by chance.
WORD = "gangplank"


@pytest.mark.parametrize("title", [f"Code {WORD}", f"\x00\u202e{WORD}", 5, {"text": WORD}, WORD * 1000])
async def test_a_thread_title_is_ignored_and_kept_nowhere(
    client: AsyncClient,
    world: World,
    source: dict,
    db_session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
    title: Any,
) -> None:
    """Whatever it is, the message is stored; next to a real mistake, the answer does not repeat it either."""
    caplog.set_level("DEBUG")
    topic = {"external_id": "77", "title": title}
    rows = await sent(
        client,
        world,
        source,
        message("1", minute=1, thread=topic),
        message("1", "Edited", minute=1, version=1, thread=topic),
        message("2", minute=2, thread={**topic, "name": "x"}),
        message("3", minute=3, thread={"title": title}),
        message("4", minute=4, thread=topic),
        gone("4"),
        message("4", minute=4, thread=topic),
    )
    assert results(rows) == ["stored", "updated", "invalid", "invalid", "stored", "updated", "dropped"]
    assert [[e["field"] for e in row["errors"]] for row in rows[2:4]] == [["thread.name"], ["thread.external_id"]]
    assert WORD not in str(rows)
    assert WORD not in caplog.text
    assert await _tables_holding(db_session, WORD) == set()
    [thread] = await _rows(db_session, source, Thread)
    assert (thread.external_thread_id, thread.title) == ("77", None)


async def test_an_edit_moves_a_message_to_another_thread(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await sent(client, world, source, message("1", thread={"external_id": "77"}))
    await sent(client, world, source, message("1", version=1, thread={"external_id": "78"}))
    threads = {t.external_thread_id: t.id for t in await _rows(db_session, source, Thread)}
    (shown,) = await _shown(client, db_session, world, source)
    assert shown["thread"] == {"id": threads["78"], "title": None}
    await sent(client, world, source, message("1", version=2))
    (shown,) = await _shown(client, db_session, world, source)
    assert shown["thread"] is None


async def test_another_sender_is_in_the_history(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await sent(client, world, source, message("1"))
    other = {"external_user_id": "502", "display_name": "Kai Moon"}
    await sent(client, world, source, message("1", version=1, sender=other))
    [row] = await _history(db_session, source)
    names = {s.id: s.label for s in await _rows(db_session, source, Speaker)}
    assert (row.action, names[row.old_speaker_id], names[row.new_speaker_id]) == (
        "change_speaker",
        "Dana Wong",
        "Kai Moon",
    )


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------


async def test_a_voice_message_is_read_with_its_transcript_and_attachment(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    words = "The tide turns at four."
    with_text = message("1", words, text_origin="transcription", attachments=[{**VOICE, "text": words}])
    without = message("2", "", minute=2, attachments=[VOICE])
    neither = message("3", "", minute=3)
    assert results(await sent(client, world, source, with_text, without, neither)) == ["stored", "stored", "invalid"]

    first, second = await _shown(client, db_session, world, source)
    assert (first["text"], first["text_origin"], second["text"]) == (words, "transcription", "")
    assert first["attachments"] == [
        {
            "kind": "voice",
            "filename": None,
            "content_type": "audio/ogg",
            "size": 9000,
            "duration_ms": 4200,
            "text": words,
        }
    ]
    assert [(a["kind"], a["text"]) for a in second["attachments"]] == [("voice", None)]
    rows = await _rows(db_session, source, PassageAttachment)
    assert {r.external_file_id for r in rows} == {"f-1"}


async def test_a_search_finds_the_words_and_the_name_of_an_attachment(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    plan = {"kind": "document", "filename": "berth_plan.pdf", "text": "Cranes stay on the north quay."}
    await sent(client, world, source, message("1", "See this", attachments=[plan]), message("2", minute=2))
    for words, found in (("north quay", 1), ("berth_plan", 1), ("berthXplan", 0), ("see this", 1), ("Message", 1)):
        shown = await _shown(client, db_session, world, source, f"?q={words}")
        assert len(shown) == found, words


async def test_a_search_finds_words_across_a_line_break(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    plan = {"kind": "document", "filename": "berth.pdf", "text": "Cranes on the\r\n\r\nnorth quay"}
    await sent(client, world, source, message("1", "Gate opens\r\nat 100% tide", attachments=[plan]))
    [shown] = await _shown(client, db_session, world, source)
    assert (shown["text"], shown["attachments"][0]["text"]) == (
        "Gate opens\nat 100% tide",
        "Cranes on the\n\nnorth quay",
    )
    for words, found in (
        ("%20%20", 1),
        ("opens at", 1),
        ("the north", 1),
        ("opens  at 100%25", 1),
        ("opens%25tide", 0),
    ):
        assert len(await _shown(client, db_session, world, source, f"?q={words}")) == found, words


async def test_a_span_over_a_line_break_is_hidden(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await sent(client, world, source, message("1", "The code\nis 7731\nfor today"))
    await _redact_span(client, db_session, world, source, 4, 16)
    [shown] = await _shown(client, db_session, world, source)
    assert shown["text"] == "The [redacted]\nfor today"


async def test_an_edit_replaces_the_attachments_as_a_whole(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    photo = {"kind": "photo", "external_file_id": "p-1"}
    await sent(client, world, source, message("1", attachments=[photo, VOICE]))
    await sent(client, world, source, message("1", version=1, attachments=[VOICE]))
    (shown,) = await _shown(client, db_session, world, source)
    assert [a["kind"] for a in shown["attachments"]] == ["voice"]
    [row] = await _history(db_session, source)
    assert (row.old_text, row.new_text, row.details["attachments"]) == (None, None, True)


async def test_a_hidden_span_takes_the_words_of_the_attachments_with_it(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    """The transcript repeats the message: hiding a part of one and leaving the other would hide nothing."""
    text = f"The gate code is {SECRET} tonight."
    await sent(client, world, source, message("1", text, attachments=[{**VOICE, "text": text}]))
    (row,) = await stored(db_session, source)
    start = text.index(SECRET)
    await _redact(
        client, db_session, world, source, {"start": start, "end": start + 4, "lock_version": row.lock_version}
    )
    (shown,) = await _shown(client, db_session, world, source)
    assert (shown["text"], shown["attachments"][0]["text"]) == ("The gate code is [redacted] tonight.", "[redacted]")
    assert await _tables_holding(db_session, SECRET) == {"conv.passage_redactions"}


# ---------------------------------------------------------------------------
# Reactions and members
# ---------------------------------------------------------------------------


async def test_reactions_are_counted_once_per_account_whatever_the_order(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    # In one batch a reaction may come before its message.
    batch = [reaction("1"), reaction("1", who="502"), reaction("1", who="502", emoji="heart"), message("1")]
    assert results(await sent(client, world, source, *batch)) == ["updated", "updated", "updated", "stored"]
    assert results(await sent(client, world, source, *batch)) == ["duplicate"] * 4
    (shown,) = await _shown(client, db_session, world, source)
    assert {r["emoji"]: r["count"] for r in shown["reactions"]} == {"+1": 2, "heart": 1}
    assert len({i for r in shown["reactions"] for i in r["speaker_ids"]}) == 2

    # Taken back at minute 5; what happened at minute 3 arrives later and changes nothing.
    rows = await sent(client, world, source, reaction("1", "remove", minute=5), reaction("1", "add", minute=3))
    assert results(rows) == ["updated", "stale"]
    (shown,) = await _shown(client, db_session, world, source)
    assert {r["emoji"]: r["count"] for r in shown["reactions"]} == {"+1": 1, "heart": 1}
    assert len(await _rows(db_session, source, PassageReaction)) == 3

    (unknown,) = await sent(client, world, source, reaction("9"))
    assert (unknown["result"], unknown["reason"]) == ("dropped", "unknown_message")


@pytest.mark.parametrize("add_first", [True, False])
async def test_of_two_events_in_the_same_second_the_removal_counts(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, add_first: bool
) -> None:
    await sent(client, world, source, message("1"))
    events = [reaction("1", "add"), reaction("1", "remove")]
    for event in events if add_first else reversed(events):
        await sent(client, world, source, event)
    assert results(await sent(client, world, source, events[0])) == ["stale"]  # sent again after a timeout
    (shown,) = await _shown(client, db_session, world, source)
    assert shown["reactions"] == []


@pytest.mark.parametrize("backwards", [True, False])
async def test_who_joined_and_left_is_kept_on_the_speaker(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, backwards: bool
) -> None:
    events = [member("joined", 1), member("left", 5), member("joined", 9)]
    for event in reversed(events) if backwards else events:
        await sent(client, world, source, event)
    assert results(await sent(client, world, source, *events)) == ["duplicate"] * 3
    db_session.expire_all()
    [speaker] = await _rows(db_session, source, Speaker)
    assert (speaker.joined_at, speaker.left_at) == (START + timedelta(minutes=9), START + timedelta(minutes=5))
    assert await stored(db_session, source) == []


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------


async def test_the_change_hook_hears_edits_deletions_and_redactions(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    heard: list[tuple[list[int], list[int]]] = []

    async def hook(_session, _conversation, changed, removed) -> None:
        heard.append(([m.number for m in changed], [m.number for m in removed]))

    monkeypatch.setattr(ingest_hooks, "_after_change", [hook])
    await sent(client, world, source, *(message(str(n), minute=n) for n in (1, 2, 3)))
    assert heard == []
    await sent(client, world, source, message("1", "New", version=1), message("2", "New", version=1), gone("2"))
    await sent(client, world, source, gone("2"), message("1", "Old", version=0), reaction("1"))
    await _redact(client, db_session, world, source, {})
    await call(client, world, "author", "DELETE", await _url(db_session, world, source, "passages/3/"))
    assert heard == [([1], [2]), ([1], []), ([], [3])]


async def test_an_event_that_fails_after_a_new_thread_leaves_no_thread_behind(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.conversations.services import chat_text

    real = chat_text.clean_and_cut
    monkeypatch.setattr(chat_text, "clean_and_cut", lambda text: ("a\x00b", False) if text == "poison" else real(text))
    topic = {"external_id": "77"}
    rows = await sent(
        client,
        world,
        source,
        message("1", "poison", minute=1, thread=topic),
        message("2", minute=2, thread=topic),
    )
    assert results(rows) == ["invalid", "stored"]
    row = await conversation_of(db_session, source)
    assert row is not None
    count = await db_session.scalar(select(func.count()).select_from(Thread).where(Thread.conversation_id == row.id))
    assert count == 1
    assert (await _shown(client, db_session, world, source))[0]["thread"] is not None


# ---------------------------------------------------------------------------
# While paused
# ---------------------------------------------------------------------------


async def _pause(db: AsyncSession, source: dict, what: str, status: str = "paused") -> None:
    stmt = (
        update(Source).where(Source.id == source["id"])
        if what == "source"
        else update(Conversation).where(Conversation.source_id == source["id"])
    )
    await db.execute(stmt.values(status=status))
    await db.commit()


@pytest.mark.parametrize("what", ["source", "conversation", "archived"])
@pytest.mark.parametrize("mode", ["purge", "hide"])
async def test_while_paused_only_deletions_are_applied(
    client: AsyncClient, world: World, db_session: AsyncSession, what: str, mode: str
) -> None:
    made = await _source(client, world, db_session, on_source_delete=mode)
    await sent(client, world, made, message("1", f"Then {SECRET}"), message("2", "Stays", minute=1))
    await _pause(db_session, made, what, "archived" if what == "archived" else "paused")
    code = "conversation_archived" if what == "archived" else f"{what}_paused"
    others = [
        message("2", "Changed", minute=1, version=1),
        message("3", "New", minute=2),
        reaction("2"),
        member("joined", 3, who="777"),
    ]
    for event in others:  # with no deletion the whole batch is refused, as ever
        refused = await send(client, world, made, event)
        assert (refused.status_code, refused.json()["errors"][0]["code"]) == (409, code)
    rows = await sent(client, world, made, others[0], gone("1"), *others[1:], gone("3"), "nonsense")
    assert results(rows) == ["paused", "updated", "paused", "paused", "paused", "stored", "invalid"]
    assert {row["reason"] for row in rows if row["result"] == "paused"} == {code}
    assert results(await sent(client, world, made, gone("1"), others[1])) == ["duplicate", "paused"]
    shown = await _shown(client, db_session, world, made)
    assert [m["text"] for m in shown] == ["[deleted]" if mode == "purge" else "[redacted]", "Stays"]
    assert len(await _rows(db_session, made, Speaker)) == 1
    assert await _rows(db_session, made, PassageReaction) == []
    row = await conversation_of(db_session, made)
    assert row is not None
    [mixed] = [b for b in await _rows(db_session, made, IngestBatch) if b.events == 7]
    assert [getattr(mixed, name) for name in RESULTS] == [1, 1, 0, 0, 1, 0]
    assert row.ingest_totals == {"stored": 3, "updated": 1, "duplicate": 1, "stale": 0, "invalid": 1, "dropped": 0}

    await _pause(db_session, made, what, "active")
    again = await sent(client, world, made, *others)
    # What was sent again counts now, except the message whose deletion came during the pause.
    assert results(again) == ["updated", "dropped", "updated", "updated"]


async def test_a_pause_does_not_widen_what_a_bot_may_do(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await sent(client, world, source, message("1"))
    await _pause(db_session, source, "conversation", "pending")
    assert (await send(client, world, source, gone("1"))).status_code == 409
    for status in ("archived", "paused"):
        await _pause(db_session, source, "conversation", status)
        assert (await send(client, world, source)).status_code == 409, status  # an empty batch
    role = await db_session.scalar(select(Role).where(Role.name == "CMC Bot"))
    assert role is not None
    role.permissions = ["view_issues"]
    await db_session.commit()
    clear_role_cache(db_session)
    assert (await send(client, world, source, gone("1"))).status_code == 403
    assert [m.text for m in await stored(db_session, source)] == ["Message 1"]


# ---------------------------------------------------------------------------
# Deleting the whole chat
# ---------------------------------------------------------------------------


async def test_a_chat_whose_source_hides_is_deleted_by_a_project_administrator(
    client: AsyncClient, world: World, hiding: dict, db_session: AsyncSession
) -> None:
    """The source hid a whole message: that counts as hidden text too."""
    await sent(client, world, hiding, message("1", f"Then {SECRET}"), gone("1"))
    row = await conversation_of(db_session, hiding)
    assert row is not None
    people = [{"user_id": world.user("author").id, "role": "owner"}, {"user_id": world.user("manager").id}]
    body = {"members": people, "lock_version": row.lock_version}
    put = await call(client, world, "author", "PUT", chat(world, row.number, "members/"), json=body)
    assert put.status_code == 200, put.text
    url = chat(world, row.number)
    assert (await call(client, world, "manager", "DELETE", url)).status_code == 403
    browser = await browser_headers(client, world.user("manager").login)
    assert (await client.delete(url, headers=browser)).status_code == 204
    client.cookies.clear()


async def test_a_chat_with_hidden_text_is_deleted_only_by_who_may_purge_it(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await sent(client, world, source, message("1", f"Then {SECRET}"))
    await _redact_span(client, db_session, world, source, 5, 9)
    role = await db_session.scalar(select(Role).where(Role.name == "CMC Bot"))
    assert role is not None
    role.permissions = [*role.permissions, "delete_conversations"]
    await db_session.commit()
    clear_role_cache(db_session)
    url = await _url(db_session, world, source, "")
    for who in ("author", "admin"):  # an API key, also an administrator's
        resp = await call(client, world, who, "DELETE", url)
        assert (resp.status_code, resp.json()["errors"][0]["code"]) == (403, "api_key_not_allowed"), who
    browser = await browser_headers(client, world.user("author").login)
    assert (await client.delete(url, headers=browser)).status_code == 403
    client.cookies.clear()
    assert len(await stored(db_session, source)) == 1
    browser = await browser_headers(client, world.user("admin").login)
    assert (await client.delete(url, headers=browser)).status_code == 204
    client.cookies.clear()
    assert await conversation_of(db_session, source) is None


async def test_once_purged_the_chat_is_deleted_as_any_other(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await sent(client, world, source, message("1", f"Then {SECRET}"))
    await _redact_span(client, db_session, world, source, 5, 9)
    await sent(client, world, source, gone("1"))  # purges what the redaction kept
    assert (await call(client, world, "admin", "DELETE", await _url(db_session, world, source, ""))).status_code == 204


async def test_a_project_with_hidden_chat_text_can_be_deleted(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await sent(client, world, source, message("1", f"Then {SECRET}"))
    await _redact_span(client, db_session, world, source, 5, 9)
    await request_and_purge(db_session, world.project, world.user("admin"))
    await db_session.commit()
    assert await conversation_of(db_session, source) is None
