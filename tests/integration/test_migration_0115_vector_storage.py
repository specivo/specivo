"""Migration 0115: vector storage per embedding model, and its downgrade.

On a database at 0114 holding embeddings and document vectors of two mock
models of the same size (committed, so Alembic's own connection sees them),
in a project with issue tracking on (search at head hides issues elsewhere,
from administrators too):

- the upgrade gives each model a ``halfvec`` partition of both tables with its
  own HNSW index, copies every row (the document vectors with their project
  and type), and drops the old index and statistics object;
- semantic search over the seeded corpus (at head, since the search code reads
  tables later revisions add) returns, for a fixed set of queries, the top 10
  the old schema ranked (ties allowed: ``halfvec`` rounds);
- the downgrade gives back the unpartitioned ``vector`` tables, the 384 index
  and the statistics object, the rows of each model, and vectors equal to the
  originals up to ``halfvec`` rounding; a second upgrade gives the 0115 shape
  again with the same rows.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. It always ends at head, and the
seeded rows (with their partitions) are always removed.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from specivo.models.user import User
from specivo.search import vectors
from specivo.services.embedding_service import EmbeddingService
from specivo.services.search_service import SearchService

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
DIMS = 64
ISSUES = 30
MODELS = ("m115-a", "m115-b")
QUERIES = ("release planning", "login error on mobile", "invoice export", "search is slow", "dark mode")
#: Scores closer than this are a tie: ``halfvec`` keeps about three significant digits.
TIE = 2e-3


def _alembic_ok(*args: str) -> None:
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


_SEED = [
    "INSERT INTO users (login, email, display_name, is_admin, status) "
    "VALUES ('m115_admin', 'm115@example.com', 'M115', true, 'active')",
    "INSERT INTO issue_statuses (name) VALUES ('M115 New')",
    "INSERT INTO trackers (name) VALUES ('M115 Bug')",
    "INSERT INTO issue_priorities (name) VALUES ('M115 Normal')",
    "INSERT INTO projects (name, identifier, key, path) VALUES ('M115', 'm115', 'MCXV', 'x')",
    "UPDATE projects SET path = id::text WHERE key = 'MCXV'",
    # Search shows an issue only where issue tracking is on, to administrators too.
    "INSERT INTO enabled_modules (project_id, name) SELECT id, 'issue_tracking' FROM projects WHERE key = 'MCXV'",
    "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id, author_id,"
    " subject, lock_version)"
    " SELECT p.id, 'MCXV', g, t.id, s.id, pr.id, u.id, 'M115 topic ' || g, 0"
    " FROM projects p, trackers t, issue_statuses s, issue_priorities pr, users u, generate_series(1, :n) g"
    " WHERE p.key = 'MCXV' AND t.name = 'M115 Bug' AND s.name = 'M115 New' AND pr.name = 'M115 Normal'"
    " AND u.login = 'm115_admin'",
    "INSERT INTO search_sources (source_type, entity_id, project_id)"
    " SELECT 'issue', i.id, i.project_id FROM issues i WHERE i.project_key = 'MCXV'",
    "INSERT INTO search_chunks (source_id, chunk_index, content)"
    " SELECT s.id, 0, i.subject FROM search_sources s JOIN issues i ON i.id = s.entity_id"
    " WHERE s.source_type = 'issue' AND i.project_key = 'MCXV'",
    "INSERT INTO embedding_models (name, provider, model_name, dimensions)"
    " VALUES ('m115-a', 'mock', 'm115-a', :d), ('m115-b', 'mock', 'm115-b', :d)",
]

_CLEANUP = [
    "DELETE FROM projects WHERE key = 'MCXV'",
    "DELETE FROM embedding_models WHERE name IN ('m115-a', 'm115-b')",
    "DELETE FROM users WHERE login = 'm115_admin'",
    "DELETE FROM trackers WHERE name = 'M115 Bug'",
    "DELETE FROM issue_statuses WHERE name = 'M115 New'",
    "DELETE FROM issue_priorities WHERE name = 'M115 Normal'",
]

_CHUNKS = (
    "SELECT c.id, c.content FROM search_chunks c JOIN search_sources s ON s.id = c.source_id"
    " JOIN projects p ON p.id = s.project_id WHERE p.key = 'MCXV' ORDER BY c.id"
)
_MODELS = "SELECT name, id FROM embedding_models WHERE name IN ('m115-a', 'm115-b')"

#: Per model: embeddings and document vectors, their chunk and source id sums.
_COUNTS = """
SELECT m.name,
       (SELECT count(*) || ':' || coalesce(sum(e.chunk_id), 0) FROM chunk_embeddings e WHERE e.model_id = m.id),
       (SELECT count(*) || ':' || coalesce(sum(v.search_source_id), 0) FROM entity_vectors v WHERE v.model_id = m.id)
  FROM embedding_models m WHERE m.name IN ('m115-a', 'm115-b') ORDER BY m.name
"""


def _vector(model: str, content: str) -> list[float]:
    """The mock provider's passage vector of *content* for *model* (each model embeds differently)."""
    return EmbeddingService()._mock_embedding(f"{model}:{content}", DIMS)


def _literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{v:.7f}" for v in vec) + "]"


async def _seed() -> dict[str, int]:
    for statement in _SEED:
        await _execute(statement, n=ISSUES, d=DIMS)
    models = dict(await _execute(_MODELS))
    for chunk_id, content in await _execute(_CHUNKS):
        for name in MODELS:
            await _execute(
                "INSERT INTO chunk_embeddings (chunk_id, model_id, embedding) VALUES (:c, :m, CAST(:v AS vector))",
                c=chunk_id,
                m=models[name],
                v=_literal(_vector(name, content)),
            )
    await _execute(
        "INSERT INTO entity_vectors (search_source_id, model_id, vector)"
        " SELECT c.source_id, e.model_id, e.embedding FROM chunk_embeddings e JOIN search_chunks c ON c.id = e.chunk_id"
        " WHERE e.model_id IN (SELECT id FROM embedding_models WHERE name IN ('m115-a', 'm115-b'))"
    )
    return models


async def _old_ranking(model: dict[str, object], query: str) -> list[tuple[int, float]]:
    """The 0114 schema's exact ranking of the issues for *query*: ``(issue id, score)``, best first."""
    vector = await EmbeddingService().generate_embedding(query, SimpleNamespace(**model), intent="query")  # type: ignore[arg-type]
    rows = await _execute(
        "SELECT i.id, 1 - (e.embedding <=> CAST(:q AS vector)) AS score FROM chunk_embeddings e"
        " JOIN search_chunks c ON c.id = e.chunk_id JOIN search_sources s ON s.id = c.source_id"
        " JOIN issues i ON i.id = s.entity_id WHERE e.model_id = :m ORDER BY score DESC, i.id LIMIT 10",
        q=_literal(vector or []),
        m=model["id"],
    )
    return [(int(i), float(s)) for i, s in rows]


async def _new_ranking(model_id: int, query: str) -> list[tuple[int, float]]:
    """Semantic search at head, through the model's index, as the admin: ``(issue id, score)``."""
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with AsyncSession(engine) as session:
            # At head only an active model may be the default (migration 0170).
            await session.execute(
                text(
                    "UPDATE embedding_models SET is_default = (id = :m),"
                    " state = CASE WHEN id = :m THEN 'active' ELSE state END"
                ),
                {"m": model_id},
            )
            await session.execute(text("SET LOCAL enable_seqscan = off"))
            user = (await session.execute(text("SELECT id FROM users WHERE login = 'm115_admin'"))).scalar_one()
            admin = await session.get(User, user)
            assert admin is not None
            results, _, _ = await SearchService().semantic_search(
                session, query, admin, limit=10, skip_count=True, resolve_identifiers=False
            )
            await session.rollback()
            return [(r.id, r.score) for r in results]
    finally:
        await engine.dispose()


def _assert_same_top(old: list[tuple[int, float]], new: list[tuple[int, float]]) -> None:
    """The same issues in the same order, except that issues whose scores tie may swap places."""
    assert len(new) == len(old) == 10
    for (old_id, old_score), (new_id, new_score) in zip(old, new, strict=True):
        assert new_score == pytest.approx(old_score, abs=TIE)
        if new_id != old_id:
            swapped = dict(old).get(new_id)
            assert swapped is not None and abs(swapped - old_score) < TIE, (old, new)


async def _assert_at_0115(models: dict[str, int]) -> None:
    for model_id in models.values():
        for table in (vectors.CHUNKS, vectors.ENTITIES):
            [(parent, indexdef)] = await _execute(
                "SELECT (SELECT inhparent::regclass::text FROM pg_inherits WHERE inhrelid = to_regclass(:p)),"
                " pg_get_indexdef(to_regclass(:i))",
                p=table.partition(model_id),
                i=table.index(model_id),
            )
            assert parent == table.parent
            assert f"halfvec({DIMS})) halfvec_cosine_ops)" in indexdef
    types = dict(
        await _execute(
            "SELECT table_name || '.' || column_name, udt_name FROM information_schema.columns"
            " WHERE (table_name, column_name) IN (('chunk_embeddings', 'embedding'), ('entity_vectors', 'vector'))"
        )
    )
    assert types == {"chunk_embeddings.embedding": "halfvec", "entity_vectors.vector": "halfvec"}
    assert await _execute("SELECT to_regclass('ix_chunk_embeddings_hnsw_384')") == [(None,)]
    assert await _execute(
        "SELECT count(*) FROM pg_statistic_ext WHERE stxname = 'st_chunk_embeddings_vector_dims'"
    ) == [(0,)]
    # The document vectors carry their source's project and type.
    assert await _execute(
        "SELECT count(*) FROM entity_vectors v JOIN search_sources s ON s.id = v.search_source_id"
        " WHERE v.model_id = ANY(:m) AND (v.project_id, v.source_type) IS DISTINCT FROM (s.project_id, s.source_type)",
        m=list(models.values()),
    ) == [(0,)]


async def _assert_at_0114() -> None:
    types = dict(
        await _execute(
            "SELECT table_name || '.' || column_name, udt_name FROM information_schema.columns"
            " WHERE (table_name, column_name) IN (('chunk_embeddings', 'embedding'), ('entity_vectors', 'vector'),"
            " ('chunk_embeddings', 'id'), ('entity_vectors', 'id'))"
        )
    )
    assert types == {
        "chunk_embeddings.embedding": "vector",
        "chunk_embeddings.id": "int8",
        "entity_vectors.vector": "vector",
        "entity_vectors.id": "int4",
    }
    assert await _execute(
        "SELECT count(*) FROM pg_partitioned_table WHERE partrelid = 'chunk_embeddings'::regclass"
    ) == [(0,)]
    [(definition,)] = await _execute("SELECT pg_get_indexdef('ix_chunk_embeddings_hnsw_384'::regclass)")
    assert "WHERE (vector_dims(embedding) = 384)" in definition
    assert await _execute(
        "SELECT count(*) FROM pg_statistic_ext WHERE stxname = 'st_chunk_embeddings_vector_dims'"
    ) == [(1,)]


async def _max_rounding(models: dict[str, int]) -> float:
    """The largest difference between a stored chunk vector and the original, over both models."""
    worst = 0.0
    for name, model_id in models.items():
        stored = dict(
            await _execute(
                "SELECT c.content, e.embedding::text FROM chunk_embeddings e JOIN search_chunks c ON c.id = e.chunk_id"
                " WHERE e.model_id = :m",
                m=model_id,
            )
        )
        for content, literal in stored.items():
            values = [float(v) for v in literal.strip("[]").split(",")]
            worst = max(worst, *(abs(a - b) for a, b in zip(values, _vector(name, content), strict=True)))
    return worst


async def test_upgrade_downgrade_upgrade_keeps_the_rows_and_the_ranking() -> None:
    defaults = await _execute("SELECT id FROM embedding_models WHERE is_default")
    try:
        _alembic_ok("downgrade", "0114")
        models = await _seed()
        counts = await _execute(_COUNTS)
        assert [(c.split(":")[0], v.split(":")[0]) for _name, c, v in counts] == [(str(ISSUES), str(ISSUES))] * 2
        old = {
            (name, query): await _old_ranking(
                {"id": models[name], "model_name": name, "provider": "mock", "dimensions": DIMS}, query
            )
            for name in MODELS
            for query in QUERIES
        }

        _alembic_ok("upgrade", "0115")
        await _assert_at_0115(models)
        assert await _execute(_COUNTS) == counts
        assert await _max_rounding(models) < 1e-3
        # Search runs today's code, which reads tables later revisions add: compare the ranking at head.
        _alembic_ok("upgrade", "head")
        for (name, query), ranking in old.items():
            _assert_same_top(ranking, await _new_ranking(models[name], query))

        _alembic_ok("downgrade", "0114")
        await _assert_at_0114()
        assert await _execute(_COUNTS) == counts
        assert await _max_rounding(models) < 1e-3

        _alembic_ok("upgrade", "head")
        await _assert_at_0115(models)
        assert await _execute(_COUNTS) == counts
    finally:
        try:
            _alembic_ok("upgrade", "head")
        finally:
            for statement in _CLEANUP[:1]:
                await _execute(statement)
            engine = create_async_engine(os.environ["DATABASE_URL"])
            try:
                async with AsyncSession(engine) as session:
                    for model_id in (await session.execute(text(_MODELS))).all():
                        await vectors.drop_model_storage(session, model_id[1])
                    await session.commit()
            finally:
                await engine.dispose()
            for statement in _CLEANUP[1:]:
                await _execute(statement)
            await _execute(
                "UPDATE embedding_models SET is_default = (id = ANY(:ids)),"
                " state = CASE WHEN id = ANY(:ids) THEN 'active' ELSE state END",
                ids=[row[0] for row in defaults],
            )
