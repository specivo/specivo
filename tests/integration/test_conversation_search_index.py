"""The search index follows every change of a conversation in the transaction of the change.

Embedding tasks never run here (nothing consumes the queue), so what these
tests see right after a request is what the request itself left behind.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.ids import month_of, uuid7_at
from specivo.conversations.models.conversation import SEARCH_INDEX_VERSION, Conversation
from specivo.conversations.models.passage import Passage
from specivo.conversations.models.search import PassageChunk
from specivo.models.search import EmbeddingModel
from specivo.services import conversation_index_backfill
from specivo.testing.no_ai import AiGuard
from tests.integration.chat_people_world import speaker_of
from tests.integration.chat_world import chat
from tests.integration.conversation_search_world import (
    NOW,
    chunks,
    embed_all,
    meeting_row,
    meeting_with,
    open_chat,
    redact,
    refs,
    said,
    texts,
    vectors_of,
    write,
)
from tests.integration.ingest_world import build_ingest_world, conversation_of, create_source, stored
from tests.integration.meeting_world import World, call, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

SECRET = "zanzibar"


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_ingest_world(db_session, "CSI")


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    return await open_chat(client, db_session, world)


async def _models(db: AsyncSession) -> list[int]:
    """Two registered models, one of them no longer the default."""
    models = [
        EmbeddingModel(name=f"csi-{n}", provider="mock", model_name="mock-384", dimensions=384, is_default=False)
        for n in range(2)
    ]
    db.add_all(models)
    await db.flush()
    return [model.id for model in models]


async def _embedded(db: AsyncSession, row: Conversation) -> list[PassageChunk]:
    """The conversation's chunks, each with a vector of two models."""
    found = await chunks(db, row)
    for model_id in await _models(db):
        await embed_all(db, found, model_id)
    await db.commit()
    assert await vectors_of(db, [chunk.id for chunk in found]) == 2 * len(found) > 0
    return found


async def _is_what_a_rebuild_makes(db: AsyncSession, row: Conversation) -> None:
    """Following each change leaves the very chunks that cutting everything again would."""
    before = [(c.id, c.content, tuple(c.passage_ids)) for c in await chunks(db, row)]
    await conversations.rebuild_search_index(db, row)
    assert [(c.id, c.content, tuple(c.passage_ids)) for c in await chunks(db, row)] == before


async def test_messages_become_turns_and_later_ones_join_them(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await write(client, world, source, said("1", "The crane is late.", minute=0))
    row = await conversation_of(db_session, source)
    assert row is not None
    (first,) = await chunks(db_session, row)
    await write(client, world, source, said("2", "It comes at nine.", minute=1), said("9", "Next topic.", minute=30))
    assert await texts(db_session, source) == ["The crane is late.\nIt comes at nine.", "Next topic."]
    # A late delivery that belongs between the two finds its turn.
    await write(client, world, source, said("3", "Or at ten.", minute=2))
    assert await texts(db_session, source) == ["The crane is late.\nIt comes at nine.\nOr at ten.", "Next topic."]
    assert first.id not in {chunk.id for chunk in await chunks(db_session, row)}
    await _is_what_a_rebuild_makes(db_session, row)


async def test_another_speaker_between_two_messages_splits_their_turn(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await write(client, world, source, said("1", "First.", minute=0), said("2", "Second.", minute=2))
    assert await texts(db_session, source) == ["First.\nSecond."]
    other = {"external_user_id": "777", "display_name": "Sam Lee"}
    await write(client, world, source, said("3", "Between.", minute=1, sender=other))
    assert await texts(db_session, source) == ["First.", "Between.", "Second."]
    row = await conversation_of(db_session, source)
    assert row is not None
    await _is_what_a_rebuild_makes(db_session, row)
    # Taking it away joins them again.
    await write(client, world, source, {"type": "delete", "external_id": "3"})
    assert await texts(db_session, source) == ["First.\nSecond."]
    await _is_what_a_rebuild_makes(db_session, row)


async def test_attachment_texts_are_indexed_with_their_message(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    voice = {"kind": "voice", "content_type": "audio/ogg", "size": 9, "external_file_id": "f", "text": "Bring the keys"}
    await write(client, world, source, said("1", "Listen", attachments=[voice]))
    assert await texts(db_session, source) == ["Listen\nBring the keys"]


async def test_an_edit_replaces_the_chunk_and_drops_its_vectors(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await write(client, world, source, said("1", f"Meet in {SECRET}"), said("8", "Unrelated", minute=60))
    row = await conversation_of(db_session, source)
    assert row is not None
    edited, untouched = await _embedded(db_session, row)
    await write(client, world, source, said("1", "Meet in Lisbon", version=1))
    assert await texts(db_session, source) == ["Meet in Lisbon", "Unrelated"]
    assert await vectors_of(db_session, [edited.id]) == 0
    assert await vectors_of(db_session, [untouched.id]) == 2  # an unchanged chunk keeps what was computed for it


async def test_a_redaction_in_a_chat_takes_the_words_and_every_vector_at_once(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await write(client, world, source, said("1", f"The code is {SECRET} tonight"), said("2", "Thanks", minute=1))
    assert len(await refs(client, world, "author", SECRET)) == 1
    row = await conversation_of(db_session, source)
    assert row is not None
    (old,) = await _embedded(db_session, row)
    (passage, _thanks) = await stored(db_session, source)

    await redact(client, world, chat(world, row.number, f"passages/{passage.number}/redact/"), passage, SECRET)

    assert await texts(db_session, source) == ["The code is [redacted] tonight\nThanks"]
    assert await vectors_of(db_session, [old.id]) == 0
    for who in ("author", "admin"):
        assert await refs(client, world, who, SECRET) == set()
        assert len(await refs(client, world, who, "tonight")) == 1


async def test_a_redaction_in_a_meeting_takes_the_words_and_every_vector_at_once(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting_with(client, world, ("Alex", f"The code is {SECRET}."), ("Alex", "Keep it safe."))
    row = await meeting_row(db_session, world, number)
    (old,) = await _embedded(db_session, row)
    passage = await db_session.scalar(select(Passage).where(Passage.conversation_id == row.id, Passage.number == 1))
    assert passage is not None
    await redact(client, world, f"{world.base}{number}/passages/1/redact/", passage, SECRET)
    assert [c.content for c in await chunks(db_session, row)] == ["The code is [redacted].\nKeep it safe."]
    assert await vectors_of(db_session, [old.id]) == 0
    assert await refs(client, world, "author", SECRET) == set()


@pytest.mark.parametrize("mode", ["purge", "hide"])
@pytest.mark.parametrize("paused", [False, True])
async def test_a_deleted_message_is_in_no_chunk(
    client: AsyncClient, world: World, db_session: AsyncSession, mode: str, paused: bool
) -> None:
    made = await create_source(client, world, settings={"on_source_delete": mode})
    source = await open_chat(client, db_session, world, source=made)
    await write(client, world, source, said("1", f"Key under {SECRET}"), said("2", "Fine", minute=1))
    row = await conversation_of(db_session, source)
    assert row is not None
    (old,) = await _embedded(db_session, row)
    if paused:
        await db_session.execute(update(Conversation).where(Conversation.id == row.id).values(status="paused"))
        await db_session.commit()
    await write(client, world, source, {"type": "delete", "external_id": "1"})
    left = {"purge": ["Fine"], "hide": ["[redacted]\nFine"]}  # hiding leaves its placeholder in the chat
    assert await texts(db_session, source) == left[mode]
    assert await vectors_of(db_session, [old.id]) == 0


async def test_a_deleted_chat_takes_its_chunks_along(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await write(client, world, source, said("1", f"Key under {SECRET}"))
    row = await conversation_of(db_session, source)
    assert row is not None
    (old,) = await _embedded(db_session, row)
    await conversations.delete_conversation(db_session, row.id)
    assert await vectors_of(db_session, [old.id]) == 0
    assert await db_session.scalar(select(PassageChunk.id).where(PassageChunk.id == old.id)) is None


async def _review(client: AsyncClient, world: World, number: int, method: str, tail: str, **body: Any) -> None:
    listed = (await call(client, world, "author", "GET", f"{world.base}{number}/passages/")).json()["items"]
    locks = {p["number"]: p["lock_version"] for p in listed}
    wanted = int(tail.split("/")[0])
    url = f"{world.base}{number}/passages/{tail}"
    resp = await call(client, world, "author", method, url, json={"lock_version": locks[wanted], **body})
    assert resp.status_code in (200, 204), resp.text


async def test_every_review_step_of_a_transcript_is_followed(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    cues = (("Alex", "We ship Friday."), ("Alex", "Priya signs."), ("Priya", "I do."), ("Alex", "Done."))
    number = await meeting_with(client, world, *cues)
    row = await meeting_row(db_session, world, number)

    async def now() -> list[str]:
        await _is_what_a_rebuild_makes(db_session, row)
        return [c.content for c in await chunks(db_session, row)]

    assert await now() == ["We ship Friday.\nPriya signs.", "I do.", "Done."]
    await _review(client, world, number, "PATCH", "1/", text="We ship Monday.")
    assert await now() == ["We ship Monday.\nPriya signs.", "I do.", "Done."]
    listed = await call(client, world, "author", "GET", f"{world.base}{number}/passages/")
    priya = next(p["speaker_id"] for p in listed.json()["items"] if p["number"] == 3)
    await _review(client, world, number, "PATCH", "2/", speaker_id=priya)
    assert await now() == ["We ship Monday.", "Priya signs.\nI do.", "Done."]
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/passages/1/split/", json={"at": 8})
    assert resp.status_code == 200, resp.text
    assert (await now())[0] == "We ship\nMonday."
    resp = await call(client, world, "author", "DELETE", f"{world.base}{number}/passages/3/")
    assert resp.status_code in (200, 204), resp.text
    assert await now() == ["We ship\nMonday.", "Priya signs.", "Done."]
    # Without what Priya said, Alex goes on.
    resp = await call(client, world, "author", "DELETE", f"{world.base}{number}/passages/2/")
    assert resp.status_code in (200, 204), resp.text
    assert await now() == ["We ship\nMonday.\nDone."]


async def test_importing_again_replaces_the_chunks(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    number = await meeting_with(client, world, ("Alex", f"Old {SECRET}"))
    files = {"file": ("b.vtt", b"WEBVTT\n\n00:00:01.000 --> 00:00:02.000\n<v Alex>New words</v>\n", "text/vtt")}
    url = f"{world.base}{number}/transcript/"
    resp = await call(client, world, "author", "POST", url, files=files, data={"mode": "replace"})
    assert resp.status_code in (200, 201), resp.text
    row = await meeting_row(db_session, world, number)
    assert [c.content for c in await chunks(db_session, row)] == ["New words"]


async def test_a_moved_meeting_is_found_at_its_new_time(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting_with(client, world, ("Alex", "The harbour budget"))
    meeting = (await call(client, world, "author", "GET", f"{world.base}{number}/")).json()
    later = (NOW + timedelta(days=1)).replace(tzinfo=None).isoformat()
    body = {"starts_at": later, "timezone": "UTC", "lock_version": meeting["lock_version"]}
    resp = await call(client, world, "author", "PATCH", f"{world.base}{number}/", json=body)
    assert resp.status_code == 200, resp.text
    day = (NOW + timedelta(days=1)).date().isoformat()
    assert await refs(client, world, "author", "harbour", date_from=day) == {f"meeting:{world.project.key}/{number}#p1"}
    assert await refs(client, world, "author", "harbour", date_to=NOW.date().isoformat()) == set()


# ---------------------------------------------------------------------------
# Taking text out, backfill, language
# ---------------------------------------------------------------------------


async def test_taking_messages_a_person_or_a_month_out_of_the_index(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    sam = {"external_user_id": "777", "display_name": "Sam Lee"}
    await write(
        client,
        world,
        source,
        said("1", f"One {SECRET}"),
        said("2", "Two", minute=1),
        said("3", "Sam here", minute=2, sender=sam),
        said("4", "Four", minute=3),
    )
    row = await conversation_of(db_session, source)
    assert row is not None
    old = await _embedded(db_session, row)
    first = (await stored(db_session, source))[0]
    gone = conversations.IndexedMessages(row.id, frozenset({first.id}))
    assert await conversations.remove_from_search(db_session, gone) == 1
    assert await texts(db_session, source) == ["Two", "Sam here", "Four"]
    assert await vectors_of(db_session, [old[0].id]) == 0

    speaker = await speaker_of(db_session, source, "777")
    person = conversations.IndexedSpeakers(frozenset({speaker.id}))
    assert await conversations.remove_from_search(db_session, person) == 1
    assert await texts(db_session, source) == ["Two", "Four"]

    month = conversations.IndexedMonth("chat", month_of(first.id))
    assert await conversations.remove_from_search(db_session, month) == 2
    assert await texts(db_session, source) == []
    assert await vectors_of(db_session, [chunk.id for chunk in old]) == 0


async def test_dropping_a_month_drops_its_chunks_and_vectors(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await write(client, world, source, said("0", "The chat is in use, so its months are made", minute=-60))
    await conversations.ensure_partitions(db_session)
    await write(client, world, source, said("1", f"Key under {SECRET}"))
    row = await conversation_of(db_session, source)
    assert row is not None
    old = (await _embedded(db_session, row))[-1]
    leaf = await db_session.scalar(
        text("SELECT CAST(tableoid AS regclass)::text FROM conv.passage_chunks WHERE id = :id"), {"id": old.id}
    )
    assert leaf is not None and month_of(old.id).strftime("%Y_%m") in leaf
    later = month_of(old.id) + timedelta(days=40)
    assert await conversations.drop_partition_month(db_session, "chat", month_of(old.id), today=later)
    assert await db_session.scalar(text("SELECT to_regclass(:leaf)"), {"leaf": leaf}) is None
    assert await vectors_of(db_session, [old.id]) == 0
    assert await texts(db_session, source) == []


async def test_what_was_stored_before_the_index_is_indexed_by_itself_once(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    number = await meeting_with(client, world, ("Alex", "The harbour budget"))
    await write(client, world, source, said("1", "The harbour crane"))
    ids = [(await meeting_row(db_session, world, number)).id]
    chat_row = await conversation_of(db_session, source)
    assert chat_row is not None
    ids.append(chat_row.id)
    await db_session.execute(text("DELETE FROM conv.passage_chunks"))
    await db_session.execute(update(Conversation).where(Conversation.id.in_(ids)).values(search_index_version=0))
    await db_session.commit()
    assert await refs(client, world, "author", "harbour") == set()

    assert await conversation_index_backfill.run(db_session) >= 2

    assert len(await refs(client, world, "author", "harbour")) == 2
    versions = await db_session.scalars(select(Conversation.search_index_version).where(Conversation.id.in_(ids)))
    assert set(versions) == {SEARCH_INDEX_VERSION}
    assert await conversation_index_backfill.run(db_session) == 0


async def test_a_conversation_that_cannot_be_indexed_stops_no_other(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await write(client, world, source, said("1", "The harbour crane"))
    chat_row = await conversation_of(db_session, source)
    number = await meeting_with(client, world, ("Alex", "The harbour budget"))
    meeting = await meeting_row(db_session, world, number)
    assert chat_row is not None and chat_row.id < meeting.id
    first, second = chat_row.id, meeting.id
    await db_session.execute(
        update(Conversation).where(Conversation.id.in_([first, second])).values(search_index_version=0)
    )
    await db_session.commit()
    rebuild = conversations.rebuild_search_index

    async def broken(session: AsyncSession, row: Conversation) -> None:
        if row.id == first:
            raise ValueError("bad row")
        await rebuild(session, row)

    monkeypatch.setattr(conversation_index_backfill.conversations, "rebuild_search_index", broken)
    with pytest.raises(RuntimeError, match="1 conversations"):
        await conversation_index_backfill.run(db_session)
    versions = await db_session.execute(
        select(Conversation.id, Conversation.search_index_version).where(Conversation.id.in_([first, second]))
    )
    assert dict(versions.tuples().all()) == {first: 0, second: SEARCH_INDEX_VERSION}


async def test_a_new_search_language_makes_the_words_of_conversations_again(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    from specivo.services.search_reindex_service import reindex_fts

    await write(client, world, source, said("1", "Contracts signed"))
    # "contract" finds "Contracts" by its English stem only.
    assert len(await refs(client, world, "author", "contract")) == 1
    world.project.fts_language = "simple"
    await db_session.commit()
    counts = await reindex_fts(db_session, project_id=world.project.id, batch_size=1)
    assert counts["conversation_chunks"] == 1
    assert await refs(client, world, "author", "contract") == set()
    assert len(await refs(client, world, "author", "contracts")) == 1


async def test_ids_say_when_a_chunk_was_written() -> None:
    moment = datetime(2026, 12, 3, tzinfo=UTC)
    assert month_of(uuid7_at(moment)) == moment.date().replace(day=1)
