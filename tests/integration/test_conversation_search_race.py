"""Two sessions at the search index of one conversation: text that is taken out never comes back."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.ids import uuid7_at

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

AT = datetime(2026, 5, 14, 9, 30, tzinfo=UTC)
#: No foreign key: neither has to exist.
PROJECT, MODEL = 987654, 987654


@dataclass(frozen=True)
class Said:
    """One stored and indexed passage."""

    conversation_id: int
    speaker_id: int
    key: conversations.ChunkKey


@pytest_asyncio.fixture
async def said(db_engine: AsyncEngine) -> AsyncIterator[Said]:
    async with AsyncSession(db_engine) as session:
        conversation_id = await session.scalar(
            text(
                "INSERT INTO conv.conversations (project_id, kind, number, lock_version)"
                " VALUES (:project, 'meeting', 1, 1) RETURNING id"
            ),
            {"project": PROJECT},
        )
        speaker_id = await session.scalar(
            text(
                "INSERT INTO conv.speakers (conversation_id, label, label_normalized)"
                " VALUES (:c, 'Dana', 'dana') RETURNING id"
            ),
            {"c": conversation_id},
        )
        ids = {
            "c": conversation_id,
            "s": speaker_id,
            "project": PROJECT,
            "at": AT,
            "p": uuid7_at(AT),
            "id": uuid7_at(AT),
        }
        await session.execute(
            text(
                "INSERT INTO conv.passages (kind, id, conversation_id, project_id, number, position, speaker_id,"
                " occurred_at, text_origin, text, lock_version)"
                " VALUES ('meeting', :p, :c, :project, 1, 1, :s, :at, 'typed', 'Hello', 1)"
            ),
            {name: ids[name] for name in ("p", "c", "project", "s", "at")},
        )
        await session.execute(
            text(
                "INSERT INTO conv.passage_chunks (kind, id, conversation_id, project_id, speaker_id, passage_ids,"
                " first_number, last_number, occurred_from, occurred_to, content, search_vector)"
                " VALUES ('meeting', :id, :c, :project, :s, ARRAY[CAST(:p AS uuid)], 1, 1, :at, :at, 'Hello', 'hello')"
            ),
            ids,
        )
        await session.commit()
        yield Said(conversation_id, speaker_id, ("meeting", ids["id"]))
        await session.rollback()
        await session.execute(text("DELETE FROM conv.conversations WHERE id = :c"), {"c": conversation_id})
        await session.commit()


async def _left(engine: AsyncEngine, said: Said) -> tuple[int, int]:
    """The chunks of the conversation, and the vectors of its old chunk."""
    async with AsyncSession(engine) as session:
        chunks = "SELECT count(*) FROM conv.passage_chunks WHERE conversation_id = :c"
        vectors = "SELECT count(*) FROM conv.passage_embeddings WHERE chunk_id = :id"
        return (
            int(await session.scalar(text(chunks), {"c": said.conversation_id}) or 0),
            int(await session.scalar(text(vectors), {"id": said.key[1]}) or 0),
        )


async def _waits(task: asyncio.Task[None]) -> None:
    await asyncio.sleep(0.4)
    assert not task.done()


async def test_a_removal_waits_for_a_vector_being_stored_and_takes_it_along(db_engine: AsyncEngine, said: Said) -> None:
    async def remove() -> None:
        async with AsyncSession(db_engine) as session:
            await conversations.remove_from_search(session, conversations.IndexedSpeakers(frozenset({said.speaker_id})))
            await session.commit()

    async with AsyncSession(db_engine) as session:
        assert await conversations.store_embeddings(session, MODEL, [(said.key, [0.1, 0.2, 0.3])]) == 1
        removal = asyncio.create_task(remove())
        await _waits(removal)
        await session.commit()
    await removal
    assert await _left(db_engine, said) == (0, 0)


async def test_a_vector_waits_for_a_removal_and_is_not_stored(db_engine: AsyncEngine, said: Said) -> None:
    async def store() -> None:
        async with AsyncSession(db_engine) as session:
            assert await conversations.store_embeddings(session, MODEL, [(said.key, [0.1, 0.2, 0.3])]) == 0
            await session.commit()

    async with AsyncSession(db_engine) as session:
        month = conversations.IndexedMonth("meeting", AT.date())
        assert await conversations.remove_from_search(session, month) >= 1
        storing = asyncio.create_task(store())
        await _waits(storing)
        await session.commit()
    await storing
    assert await _left(db_engine, said) == (0, 0)


async def test_indexing_waits_for_a_removal_and_does_not_bring_the_text_back(
    db_engine: AsyncEngine, said: Said
) -> None:
    async def index() -> None:
        async with AsyncSession(db_engine) as session:
            row = await conversations.lock(session, await conversations.get(session, said.conversation_id))
            await conversations.rebuild_search_index(session, row)
            await session.commit()

    async with AsyncSession(db_engine) as session:
        person = conversations.IndexedSpeakers(frozenset({said.speaker_id}))
        assert await conversations.remove_from_search(session, person) == 1
        indexing = asyncio.create_task(index())
        await _waits(indexing)
        await session.execute(text("DELETE FROM conv.passages WHERE speaker_id = :s"), {"s": said.speaker_id})
        await session.commit()
    await indexing
    assert await _left(db_engine, said) == (0, 0)
