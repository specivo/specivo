"""Two transactions writing the chunks of one source take turns and leave exactly the last one's chunks.

The chunk writer locks the source row (``FOR NO KEY UPDATE``) before it reads
and diffs the stored chunks, so the second writer waits for the first to
commit and then diffs against what it committed: no duplicate chunk index, no
chunk missing. Runs on its own committed connections (not the test's rolled
back transaction) and removes what it wrote, so it is ``serial``.
"""

from __future__ import annotations

import asyncio
import os

import pytest
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, create_async_engine

from specivo.models.project import Project
from specivo.services.search_index_service import write_source_chunks
from tests.factories.project import ProjectFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

#: An entity id no other test uses; the source rows are written directly.
_ENTITY = 9_100_000_017


async def _write(conn: AsyncConnection, project_id: int, chunks: list[str]) -> bool:
    return await conn.run_sync(lambda c: write_source_chunks(c, "wiki_page", _ENTITY, project_id, chunks))


async def _stored(conn: AsyncConnection) -> list[tuple[int, str]]:
    result = await conn.execute(
        text(
            "SELECT c.chunk_index, c.content FROM search_chunks c JOIN search_sources s ON s.id = c.source_id"
            " WHERE s.source_type = 'wiki_page' AND s.entity_id = :e ORDER BY c.chunk_index"
        ),
        {"e": _ENTITY},
    )
    return [tuple(row) for row in result.all()]


@pytest.mark.parametrize("existing", [False, True], ids=["new-source", "existing-source"])
async def test_two_writers_of_one_source_take_turns(existing: bool) -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    project = ProjectFactory.build(key="CHCC", identifier="chunk-concurrency", name="Chunk Concurrency")
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            session.add(project)
            await session.commit()
            project_id = project.id
        async with engine.begin() as setup:
            if existing:
                await _write(setup, project_id, ["shared", "old one", "old two"])

        first_chunks = ["shared", "first a", "first b", "first c"]
        second_chunks = ["second", "shared", "first b"]
        async with engine.connect() as first, engine.connect() as second:
            await first.begin()
            await _write(first, project_id, first_chunks)

            await second.begin()
            await second.execute(text("SET LOCAL lock_timeout = '20s'"))
            waiting = asyncio.create_task(_write(second, project_id, second_chunks))
            await asyncio.sleep(0.5)
            assert not waiting.done(), "the second writer must wait for the first"

            await first.commit()
            await asyncio.wait_for(waiting, timeout=20)
            await second.commit()

        async with engine.connect() as check:
            assert await _stored(check) == list(enumerate(second_chunks))
    finally:
        async with engine.begin() as cleanup:
            await cleanup.execute(
                text("DELETE FROM search_sources WHERE source_type = 'wiki_page' AND entity_id = :e"), {"e": _ENTITY}
            )
            await cleanup.execute(delete(Project.__table__).where(Project.__table__.c.key == "CHCC"))
        await engine.dispose()


async def _chunk_ids(conn: AsyncConnection) -> dict[str, int]:
    result = await conn.execute(
        text(
            "SELECT c.content, c.id FROM search_chunks c JOIN search_sources s ON s.id = c.source_id"
            " WHERE s.source_type = 'wiki_page' AND s.entity_id = :e"
        ),
        {"e": _ENTITY},
    )
    return {content: chunk_id for content, chunk_id in result.all()}


async def test_writer_waits_for_an_embedding_in_flight_without_deadlock() -> None:
    """An embedding writer holds the chunks FOR SHARE in id order; a writer that deletes one and moves others waits.

    The writer below deletes the highest chunk id and moves the lowest. Had it
    locked them in that order, it would hold the high chunk while waiting for the
    low one, and the embedder's next lock (the high chunk) would close a cycle.
    """
    engine = create_async_engine(os.environ["DATABASE_URL"])
    project = ProjectFactory.build(key="CHCD", identifier="chunk-deadlock", name="Chunk Deadlock")
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            session.add(project)
            await session.commit()
            project_id = project.id
        async with engine.begin() as setup:
            await _write(setup, project_id, ["alpha", "beta", "gamma"])
            ids = await _chunk_ids(setup)
        low, high = ids["alpha"], ids["gamma"]
        assert low < ids["beta"] < high

        async with engine.connect() as embedder, engine.connect() as writer:
            await embedder.begin()
            await embedder.execute(text("SET LOCAL lock_timeout = '10s'"))
            await embedder.execute(text("SELECT id FROM search_chunks WHERE id = :i FOR SHARE"), {"i": low})

            await writer.begin()
            await writer.execute(text("SET LOCAL lock_timeout = '20s'"))
            # beta, alpha: moves alpha (low id) and beta, deletes gamma (high id).
            waiting = asyncio.create_task(_write(writer, project_id, ["beta", "alpha"]))
            await asyncio.sleep(0.5)
            assert not waiting.done(), "the writer must wait for the embedding writer"

            # The embedder's next chunk, in id order: it must not be held by the waiting writer.
            await embedder.execute(text("SELECT id FROM search_chunks WHERE id = :i FOR SHARE"), {"i": high})
            await embedder.commit()

            await asyncio.wait_for(waiting, timeout=20)
            await writer.commit()

        async with engine.connect() as check:
            assert await _stored(check) == [(0, "beta"), (1, "alpha")]
            assert await _chunk_ids(check) == {"beta": ids["beta"], "alpha": low}
    finally:
        async with engine.begin() as cleanup:
            await cleanup.execute(
                text("DELETE FROM search_sources WHERE source_type = 'wiki_page' AND entity_id = :e"), {"e": _ENTITY}
            )
            await cleanup.execute(delete(Project.__table__).where(Project.__table__.c.key == "CHCD"))
        await engine.dispose()
