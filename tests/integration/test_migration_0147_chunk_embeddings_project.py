"""Migration 0147: chunk embeddings carry their chunk's project.

Seeded at 0146: a model with its partition and HNSW index (as
``ensure_model_storage`` makes them), two projects, and three embedded chunks
of a source in the first.

- Upgrade copies each chunk's project into its embeddings (NOT NULL), adds
  ``ix_chunk_embeddings_project_id`` on the partition, keeps the HNSW index
  (rebuilt) and the triggers: an embedding written afterwards gets its
  chunk's project whatever it is given, and moving the source (its chunks
  rewritten) moves the embeddings.
- Downgrade drops the triggers, their functions, the index and the column,
  and leaves the HNSW index and the rows.

Runs Alembic in a subprocess against the test database (``serial``). The
upgrade always ends at head, even when an assertion fails half-way. Rows it
inserts are committed for real and deleted at the end.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_KEYS = ("MCEPA", "MCEPB")
_MODEL = "m147-model"
_DIMS = 3


def _alembic(*args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=_REPO_ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


async def _execute(sql: str, **params: object) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _model_id() -> int | None:
    rows = await _execute("SELECT id FROM embedding_models WHERE name = :name", name=_MODEL)
    return int(rows[0][0]) if rows else None


async def _cleanup() -> None:
    model_id = await _model_id()
    if model_id is not None:
        await _execute(f"DROP TABLE IF EXISTS chunk_embeddings_m{model_id}")
        await _execute("DELETE FROM embedding_models WHERE id = :id", id=model_id)
    await _execute("DELETE FROM projects WHERE key = ANY(:keys)", keys=list(_KEYS))


async def _seed() -> int:
    for key in _KEYS:
        await _execute(
            "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
            " VALUES (:name, :identifier, :key, :path, 1, false, false, 0)",
            name=key,
            identifier=key.lower(),
            key=key,
            path=key.lower(),
        )
    await _execute(
        "INSERT INTO embedding_models (name, provider, model_name, dimensions) VALUES (:name, 'mock', 'mock-3', :dims)",
        name=_MODEL,
        dims=_DIMS,
    )
    model_id = await _model_id()
    assert model_id is not None
    partition = f"chunk_embeddings_m{model_id}"
    await _execute(f"CREATE TABLE {partition} (LIKE chunk_embeddings INCLUDING DEFAULTS INCLUDING CONSTRAINTS)")
    await _execute(f"ALTER TABLE chunk_embeddings ATTACH PARTITION {partition} FOR VALUES IN ({model_id})")
    await _execute(
        f"CREATE INDEX ix_chunk_embeddings_m{model_id}_hnsw ON {partition}"
        f" USING hnsw ((embedding::halfvec({_DIMS})) halfvec_cosine_ops)"
    )
    await _execute(
        "INSERT INTO search_sources (source_type, entity_id, project_id)"
        " SELECT 'issue', 9147001, id FROM projects WHERE key = :key",
        key=_KEYS[0],
    )
    for index in range(3):
        await _execute(
            "INSERT INTO search_chunks (source_id, chunk_index, content)"
            " SELECT id, CAST(:index AS integer), 'Pinecone ledger ' || CAST(:index AS integer)"
            " FROM search_sources WHERE source_type = 'issue' AND entity_id = 9147001",
            index=index,
        )
    await _execute(
        "INSERT INTO chunk_embeddings (chunk_id, model_id, embedding)"
        " SELECT sc.id, :m, CAST('[1,0,0]' AS halfvec) FROM search_chunks sc"
        " JOIN search_sources ss ON ss.id = sc.source_id WHERE ss.entity_id = 9147001 AND sc.chunk_index < 2",
        m=model_id,
    )
    return model_id


async def _project_ids(model_id: int) -> list[str]:
    """The project key each of the source's embeddings says, by chunk index."""
    rows = await _execute(
        "SELECT p.key FROM chunk_embeddings ce JOIN search_chunks sc ON sc.id = ce.chunk_id"
        " LEFT JOIN projects p ON p.id = ce.project_id"
        " WHERE ce.model_id = :m ORDER BY sc.chunk_index",
        m=model_id,
    )
    return [row[0] for row in rows]


async def _column() -> list[str]:
    rows = await _execute(
        "SELECT is_nullable FROM information_schema.columns"
        " WHERE table_name = 'chunk_embeddings' AND column_name = 'project_id'"
    )
    return [row[0] for row in rows]


async def _indexes(table: str) -> set[str]:
    rows = await _execute("SELECT indexname FROM pg_indexes WHERE tablename = :table", table=table)
    return {row[0] for row in rows}


async def _triggers() -> set[str]:
    rows = await _execute(
        "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal"
        " AND tgname IN ('trg_chunk_embeddings_project', 'trg_chunk_embeddings_project_update',"
        " 'trg_search_chunks_embedding_project')"
        " AND tgrelid IN ('chunk_embeddings'::regclass, 'search_chunks'::regclass)"
    )
    return {row[0] for row in rows}


async def test_embeddings_get_their_chunks_project_and_keep_it() -> None:
    await _cleanup()
    _alembic("downgrade", "0146")
    try:
        model_id = await _seed()
        partition = f"chunk_embeddings_m{model_id}"
        assert await _column() == []

        _alembic("upgrade", "0147")
        assert await _column() == ["NO"]
        assert await _project_ids(model_id) == ["MCEPA", "MCEPA"]
        assert {f"ix_chunk_embeddings_m{model_id}_hnsw"} <= await _indexes(partition)
        assert "ix_chunk_embeddings_project_id" in await _indexes("chunk_embeddings")
        assert len(await _indexes(partition)) == 3  # primary key, HNSW, project
        assert await _triggers() == {
            "trg_chunk_embeddings_project",
            "trg_chunk_embeddings_project_update",
            "trg_search_chunks_embedding_project",
        }

        # Written afterwards: the chunk's project, whatever the writer gives.
        await _execute(
            "INSERT INTO chunk_embeddings (chunk_id, model_id, project_id, embedding)"
            " SELECT sc.id, :m, p.id, CAST('[0,1,0]' AS halfvec) FROM search_chunks sc"
            " JOIN search_sources ss ON ss.id = sc.source_id, projects p"
            " WHERE ss.entity_id = 9147001 AND sc.chunk_index = 2 AND p.key = :other",
            m=model_id,
            other=_KEYS[1],
        )
        assert await _project_ids(model_id) == ["MCEPA", "MCEPA", "MCEPA"]
        # An update of the copy is replaced by the chunk's project as well.
        await _execute(
            "UPDATE chunk_embeddings SET project_id = (SELECT id FROM projects WHERE key = :other) WHERE model_id = :m",
            m=model_id,
            other=_KEYS[1],
        )
        assert await _project_ids(model_id) == ["MCEPA", "MCEPA", "MCEPA"]

        # The source moves: its chunks are rewritten, and the embeddings follow.
        await _execute(
            "UPDATE search_sources SET project_id = (SELECT id FROM projects WHERE key = :other)"
            " WHERE entity_id = 9147001",
            other=_KEYS[1],
        )
        await _execute(
            "UPDATE search_chunks SET content = content"
            " WHERE source_id = (SELECT id FROM search_sources WHERE entity_id = 9147001)"
        )
        assert await _project_ids(model_id) == ["MCEPB", "MCEPB", "MCEPB"]

        _alembic("downgrade", "0146")
        assert await _column() == []
        assert await _triggers() == set()
        functions = await _execute(
            "SELECT proname FROM pg_proc"
            " WHERE proname IN ('chunk_embeddings_project_fill', 'search_chunks_embedding_project')"
        )
        assert functions == []
        assert await _indexes(partition) == {f"{partition}_pkey", f"ix_chunk_embeddings_m{model_id}_hnsw"}
        rows = await _execute("SELECT count(*) FROM chunk_embeddings WHERE model_id = :m", m=model_id)
        assert rows[0][0] == 3
        # Without the copy, chunks still take a source's move (the 0141 trigger).
        await _execute(
            "UPDATE search_chunks SET content = content"
            " WHERE source_id = (SELECT id FROM search_sources WHERE entity_id = 9147001)"
        )
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
