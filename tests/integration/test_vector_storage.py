"""Vector storage per embedding model: a partition and an HNSW index each, dropped with the model.

- Two models *of the same size* each get their own partition and index, and a
  search with one never ranks the other's vectors: the same chunk carries a
  perfect match in one model and a poor one in the other (planted vectors).
- The nearest-chunk query is answered through the model's own index
  (``EXPLAIN`` on a freshly built index, sequential scans off) and agrees with
  the exact ranking.
- Deleting a model detaches and drops its partitions: no ``DELETE`` on the
  vector tables in the statements sent, the other model's rows untouched; the
  default model is refused.
- ``ensure_model_storage`` is idempotent, refuses a size pgvector cannot index,
  and two concurrent calls create one partition (serial: it commits).
- Writes, coverage and the document vectors (project and type on the row,
  following a move).
- With no embedding model, search never reaches the vector store.

Rows are inserted with plain SQL, so no indexing event fires and the vectors
are exactly the planted ones.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import event as sa_event
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from specivo.core.vector_partitions import VectorStorageError
from specivo.models.project import Project
from specivo.models.search import EmbeddingModel, SearchChunk, SearchSource
from specivo.models.user import User
from specivo.models.vectors import EntityVector
from specivo.search import vectors
from specivo.services.embedding_service import EmbeddingService
from specivo.services.link_suggestion_service import refresh_vectors
from specivo.services.search_index_service import _rescope_sources
from specivo.services.search_service import SearchService
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory
from tests.integration.vector_index_helpers import index_name, private_index_scans
from tests.integration.vector_storage import add_model

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

DIMS = 8
URL = "/api/v1/admin/embedding-models/{id}/"


def _axis(i: int) -> list[float]:
    vec = [0.0] * DIMS
    vec[i] = 1.0
    return vec


def _mix(a: int, b: int, weight: float) -> list[float]:
    """A unit vector between axes *a* and *b*: cosine *weight* to axis *a*."""
    vec = [0.0] * DIMS
    vec[a] = weight
    vec[b] = (1 - weight * weight) ** 0.5
    return vec


@dataclass
class World:
    admin: User
    project: Project
    other: Project
    lookups: dict[str, int]
    query: dict[str, list[float]]
    seq: int = 0


@pytest_asyncio.fixture
async def world(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    status = StatusFactory.build(name="Vst New")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="Vst Bug", default_status_id=status.id)
    priority = PriorityFactory.build(name="Vst Normal")
    admin = AdminUserFactory.build(login="vst_admin", status="active")
    project = ProjectFactory.build(key="VST", identifier="vst", is_public=False)
    other = ProjectFactory.build(key="VSTB", identifier="vst-b", is_public=False)
    db_session.add_all([tracker, priority, admin, project, other])
    await db_session.flush()
    await db_session.execute(update(EmbeddingModel).values(is_default=False))
    query = {"vector": _axis(0)}

    async def fixed_embedding(self, text_: str, model_: EmbeddingModel, intent: str = "passage") -> list[float]:
        return query["vector"]

    monkeypatch.setattr(EmbeddingService, "generate_embedding", fixed_embedding)
    yield World(
        admin=admin,
        project=project,
        other=other,
        lookups={"t": tracker.id, "s": status.id, "pr": priority.id, "a": admin.id},
        query=query,
    )


async def _model(db: AsyncSession, name: str, *, dims: int = DIMS, default: bool = False) -> EmbeddingModel:
    return await add_model(
        db, name=name, provider="mock", model_name=f"{name}-{dims}", dimensions=dims, is_default=default
    )


async def _issue_chunk(db: AsyncSession, world: World, subject: str, project: Project | None = None) -> tuple[int, int]:
    """An issue with one search chunk; ``(issue id, chunk id)``."""
    project = project or world.project
    world.seq += 1
    issue_id = (
        await db.execute(
            text(
                "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id,"
                " author_id, subject, lock_version) VALUES (:p, :k, :n, :t, :s, :pr, :a, :subj, 1) RETURNING id"
            ),
            {"p": project.id, "k": project.key, "n": world.seq, "subj": subject, **world.lookups},
        )
    ).scalar_one()
    source_id = (
        await db.execute(
            text(
                "INSERT INTO search_sources (source_type, entity_id, project_id) VALUES ('issue', :e, :p) RETURNING id"
            ),
            {"e": issue_id, "p": project.id},
        )
    ).scalar_one()
    chunk_id = (
        await db.execute(
            text("INSERT INTO search_chunks (source_id, chunk_index, content) VALUES (:s, 0, :c) RETURNING id"),
            {"s": source_id, "c": subject},
        )
    ).scalar_one()
    return issue_id, chunk_id


async def _catalogue(db: AsyncSession, model_id: int) -> dict[str, Any]:
    """Each vector table's partition of *model_id* (its parent) and the table its HNSW index is on."""
    found: dict[str, Any] = {}
    for table in (vectors.CHUNKS, vectors.ENTITIES):
        row = (
            await db.execute(
                text(
                    "SELECT (SELECT inhparent::regclass::text FROM pg_inherits WHERE inhrelid = to_regclass(:p)),"
                    " (SELECT indrelid::regclass::text FROM pg_index WHERE indexrelid = to_regclass(:i))"
                ),
                {"p": table.partition(model_id), "i": table.index(model_id)},
            )
        ).one()
        found[table.parent] = tuple(row)
    return found


async def _semantic_ids(db: AsyncSession, user: User) -> list[int]:
    results, _, _ = await SearchService().semantic_search(
        db, "planted", user, limit=10, skip_count=True, resolve_identifiers=False
    )
    return [r.id for r in results]


async def _default(db: AsyncSession, model: EmbeddingModel) -> None:
    await db.execute(update(EmbeddingModel).values(is_default=False))
    await db.flush()
    model.is_default = True
    await db.flush()


# ---------------------------------------------------------------------------
# Two models of the same size
# ---------------------------------------------------------------------------


async def test_two_models_of_one_size_have_their_own_partition_and_index(
    db_session: AsyncSession, world: World
) -> None:
    first = await _model(db_session, "vst-first", default=True)
    second = await _model(db_session, "vst-second")
    for model in (first, second):
        assert await _catalogue(db_session, model.id) == {
            "chunk_embeddings": ("chunk_embeddings", f"chunk_embeddings_m{model.id}"),
            "entity_vectors": ("entity_vectors", f"entity_vectors_m{model.id}"),
        }

    # The same two chunks, planted the other way round in each model.
    near_issue, near_chunk = await _issue_chunk(db_session, world, "Planted near")
    far_issue, far_chunk = await _issue_chunk(db_session, world, "Planted far")
    await vectors.upsert(db_session, first.id, near_chunk, _axis(0))
    await vectors.upsert(db_session, first.id, far_chunk, _mix(0, 1, 0.2))
    await vectors.upsert(db_session, second.id, near_chunk, _mix(0, 1, 0.2))
    await vectors.upsert(db_session, second.id, far_chunk, _axis(0))

    for model, best, other in ((first, near_chunk, far_chunk), (second, far_chunk, near_chunk)):
        async with private_index_scans(db_session, model):
            ranked = await vectors.nearest(db_session, model, _axis(0), 10)
            plan = "\n".join(
                (
                    await db_session.execute(
                        text("EXPLAIN " + vectors.nearest_sql(model)),
                        {"query_vector": str(_axis(0)), "candidates": 10},
                    )
                ).scalars()
            )
        assert [chunk for chunk, _ in ranked] == [best, other]
        assert ranked[0][1] == pytest.approx(1.0, abs=1e-3)
        assert ranked[1][1] == pytest.approx(0.2, abs=1e-2)
        assert f"Index Scan using {index_name(model)} on chunk_embeddings_m{model.id}" in plan, plan
        assert "Seq Scan" not in plan, plan

    # Search with each model as the default ranks that model's vectors only.
    assert await _semantic_ids(db_session, world.admin) == [near_issue, far_issue]
    await _default(db_session, second)
    assert await _semantic_ids(db_session, world.admin) == [far_issue, near_issue]


async def test_the_index_agrees_with_the_exact_ranking(db_session: AsyncSession, world: World) -> None:
    model = await _model(db_session, "vst-exact", default=True)
    chunks = []
    for n in range(40):
        _issue, chunk = await _issue_chunk(db_session, world, f"Ranked {n}")
        await vectors.upsert(db_session, model.id, chunk, _mix(0, 1 + n % 7, 0.99 - n * 0.02))
        chunks.append(chunk)
    exact = (
        await db_session.execute(
            text(f"SELECT chunk_id FROM ({vectors.scored_sql(model)}) s ORDER BY score DESC, chunk_id LIMIT 10"),
            {"query_vector": str(_axis(0))},
        )
    ).scalars()
    async with private_index_scans(db_session, model):
        via_index = await vectors.nearest(db_session, model, _axis(0), 10)
    assert [chunk for chunk, _ in via_index] == list(exact) == chunks[:10]


# ---------------------------------------------------------------------------
# Retiring a model
# ---------------------------------------------------------------------------


async def test_deleting_a_model_drops_its_partitions_and_keeps_the_others_rows(
    db_session: AsyncSession, world: World, admin_client: Any
) -> None:
    kept = await _model(db_session, "vst-kept", default=True)
    gone = await _model(db_session, "vst-gone")
    _issue, chunk = await _issue_chunk(db_session, world, "Both models")
    _issue2, chunk2 = await _issue_chunk(db_session, world, "Kept model only")
    for model in (kept, gone):
        await vectors.upsert(db_session, model.id, chunk, _axis(0))
    await vectors.upsert(db_session, kept.id, chunk2, _axis(1))
    await refresh_vectors(db_session, gone.id, project_id=world.project.id)
    await db_session.commit()

    statements: list[str] = []
    conn = (await db_session.connection()).sync_connection
    assert conn is not None

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(" ".join(statement.split()))

    sa_event.listen(conn, "before_cursor_execute", record)
    try:
        response = await admin_client.delete(URL.format(id=gone.id))
    finally:
        sa_event.remove(conn, "before_cursor_execute", record)
    assert response.status_code == 204, response.text

    assert not [s for s in statements if s.upper().startswith(("DELETE FROM CHUNK_EMBEDDINGS", "DELETE FROM ENTITY_V"))]
    assert f"ALTER TABLE chunk_embeddings DETACH PARTITION chunk_embeddings_m{gone.id}" in statements
    assert f"DROP TABLE chunk_embeddings_m{gone.id}" in statements
    assert f"DROP TABLE entity_vectors_m{gone.id}" in statements
    assert await _catalogue(db_session, gone.id) == {"chunk_embeddings": (None, None), "entity_vectors": (None, None)}
    assert await db_session.scalar(select(EmbeddingModel.id).where(EmbeddingModel.id == gone.id)) is None
    assert await vectors.count_embeddings(db_session, kept.id) == 2
    assert await vectors.count_embeddings(db_session, gone.id) == 0

    # The default model is refused, and keeps its vectors.
    response = await admin_client.delete(URL.format(id=kept.id))
    assert response.status_code == 409, response.text
    assert "embedding_model_is_default" in response.text
    assert await vectors.count_embeddings(db_session, kept.id) == 2


# ---------------------------------------------------------------------------
# Creating the storage
# ---------------------------------------------------------------------------


async def test_ensure_is_idempotent(db_session: AsyncSession, world: World) -> None:
    model = await _model(db_session, "vst-again")
    assert await vectors.ensure_model_storage(db_session, model) is False
    count = await db_session.scalar(
        text("SELECT count(*) FROM pg_inherits WHERE inhrelid IN (to_regclass(:c), to_regclass(:e))"),
        {"c": vectors.CHUNKS.partition(model.id), "e": vectors.ENTITIES.partition(model.id)},
    )
    assert count == 2


async def test_a_lost_index_is_rebuilt(db_session: AsyncSession, world: World) -> None:
    model = await _model(db_session, "vst-repair")
    _issue, chunk = await _issue_chunk(db_session, world, "Repair")
    await vectors.upsert(db_session, model.id, chunk, _axis(2))
    await db_session.execute(text(f"DROP INDEX {index_name(model)}"))
    assert await vectors.ensure_model_storage(db_session, model) is True
    assert (await _catalogue(db_session, model.id))["chunk_embeddings"][1] == f"chunk_embeddings_m{model.id}"


async def test_a_size_pgvector_cannot_index_is_refused_before_anything_is_created(
    db_session: AsyncSession, world: World
) -> None:
    model = EmbeddingModel(name="vst-huge", provider="mock", model_name="huge", dimensions=4001)
    db_session.add(model)
    await db_session.flush()
    with pytest.raises(VectorStorageError, match="4001 dimensions"):
        await vectors.ensure_model_storage(db_session, model)
    assert await _catalogue(db_session, model.id) == {"chunk_embeddings": (None, None), "entity_vectors": (None, None)}


@pytest.mark.serial
async def test_two_concurrent_calls_create_one_partition() -> None:
    """Two sessions ensure one model at once: one creates the storage, the other waits and finds it."""
    engine = create_async_engine(os.environ["DATABASE_URL"])
    model_id: int | None = None
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            model = EmbeddingModel(name="vst-concurrent", provider="mock", model_name="concurrent", dimensions=DIMS)
            session.add(model)
            await session.commit()
            model_id = model.id

        async def ensure() -> bool:
            async with AsyncSession(engine) as session:
                row = await session.get(EmbeddingModel, model_id)
                assert row is not None
                created = await vectors.ensure_model_storage(session, row)
                await asyncio.sleep(0.2)  # hold the lock while the other call waits for it
                await session.commit()
                return created

        assert sorted(await asyncio.gather(ensure(), ensure())) == [False, True]
        async with AsyncSession(engine) as session:
            assert await _catalogue(session, model_id) == {
                "chunk_embeddings": ("chunk_embeddings", f"chunk_embeddings_m{model_id}"),
                "entity_vectors": ("entity_vectors", f"entity_vectors_m{model_id}"),
            }
    finally:
        if model_id is not None:
            async with AsyncSession(engine) as session:
                await vectors.retire_model_storage(session, model_id)
                await session.execute(text("DELETE FROM embedding_models WHERE id = :id"), {"id": model_id})
                await session.commit()
        await engine.dispose()


@pytest.mark.serial
async def test_a_delete_behind_a_long_writer_gives_up_quickly(monkeypatch: pytest.MonkeyPatch) -> None:
    """A writer holds the embeddings table: the delete waits LOCK_TIMEOUT, answers busy, changes nothing."""
    from specivo.core import vector_partitions
    from specivo.core.exceptions import AppError

    monkeypatch.setattr(vector_partitions, "LOCK_TIMEOUT", "500ms")
    engine = create_async_engine(os.environ["DATABASE_URL"])
    model_id: int | None = None
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            model = EmbeddingModel(name="vst-busy", provider="mock", model_name="busy", dimensions=DIMS)
            session.add(model)
            await session.flush()
            await vectors.ensure_model_storage(session, model)
            await session.commit()
            model_id = model.id
        async with engine.connect() as writer:
            await writer.execute(text("LOCK TABLE chunk_embeddings IN ROW EXCLUSIVE MODE"))
            async with AsyncSession(engine) as session:
                row = await session.get(EmbeddingModel, model_id)
                assert row is not None
                with pytest.raises(AppError) as raised:
                    await EmbeddingService().delete_model(session, row)
                assert (raised.value.code, raised.value.status_code) == ("vector_storage_busy", 409)
            await writer.rollback()
        async with AsyncSession(engine) as session:
            assert (await _catalogue(session, model_id))["chunk_embeddings"][0] == "chunk_embeddings"
    finally:
        if model_id is not None:
            async with AsyncSession(engine) as session:
                await vectors.retire_model_storage(session, model_id)
                await session.execute(text("DELETE FROM embedding_models WHERE id = :id"), {"id": model_id})
                await session.commit()
        await engine.dispose()


async def test_the_seed_logs_a_missing_index_rather_than_building_it(
    db_session: AsyncSession, world: World, caplog: pytest.LogCaptureFixture
) -> None:
    model = await _model(db_session, "vst-seedidx")
    await db_session.execute(text(f"DROP INDEX {index_name(model)}"))
    with caplog.at_level("WARNING", logger="specivo.core.vector_partitions"):
        assert await vectors.ensure_model_storage(db_session, model, build_index=False) is False
    assert "is missing; a backfill of the model builds it" in caplog.text
    assert (await _catalogue(db_session, model.id))["chunk_embeddings"][1] is None


# ---------------------------------------------------------------------------
# Writes, coverage, document vectors
# ---------------------------------------------------------------------------


async def test_upsert_keeps_or_replaces_and_delete_for_chunks_is_per_model(
    db_session: AsyncSession, world: World
) -> None:
    first = await _model(db_session, "vst-w1")
    second = await _model(db_session, "vst-w2")
    _issue, chunk = await _issue_chunk(db_session, world, "Written")
    lacking = select(SearchChunk.id).where(SearchChunk.id == chunk, vectors.lacks_embedding(first.id))
    assert await db_session.scalar(lacking) == chunk

    await vectors.upsert(db_session, first.id, chunk, _axis(0))
    await vectors.upsert(db_session, first.id, chunk, _axis(1))  # kept: no replace
    assert await db_session.scalar(lacking) is None
    assert (await vectors.nearest(db_session, first, _axis(0), 1))[0][1] == pytest.approx(1.0, abs=1e-3)
    await vectors.upsert(db_session, first.id, chunk, _axis(1), replace=True)
    assert (await vectors.nearest(db_session, first, _axis(0), 1))[0][1] == pytest.approx(0.0, abs=1e-3)

    await vectors.upsert(db_session, second.id, chunk, _axis(0))
    assert await vectors.delete_for_chunks(db_session, [chunk], first.id) == 1
    assert (
        await vectors.count_embeddings(db_session, first.id),
        await vectors.count_embeddings(db_session, second.id),
    ) == (0, 1)
    assert await vectors.delete_for_chunks(db_session, [chunk]) == 1
    assert await vectors.delete_for_chunks(db_session, []) == 0


async def test_document_vectors_carry_project_and_type_and_follow_a_move(
    db_session: AsyncSession, world: World
) -> None:
    model = await _model(db_session, "vst-docs", default=True)
    _issue, chunk = await _issue_chunk(db_session, world, "Moving issue")
    await vectors.upsert(db_session, model.id, chunk, _axis(3))
    await refresh_vectors(db_session, model.id, project_id=world.project.id)
    source_id = await db_session.scalar(select(SearchChunk.source_id).where(SearchChunk.id == chunk))
    row = (
        await db_session.execute(select(EntityVector).where(EntityVector.search_source_id == source_id))
    ).scalar_one()
    assert (row.model_id, row.project_id, row.source_type) == (model.id, world.project.id, "issue")

    await db_session.run_sync(lambda s: _rescope_sources(s.connection(), [source_id], world.other.id))
    project_id = await db_session.scalar(
        select(EntityVector.project_id)
        .where(EntityVector.search_source_id == source_id)
        .execution_options(populate_existing=True)
    )
    assert project_id == world.other.id
    assert (
        await db_session.scalar(select(SearchSource.project_id).where(SearchSource.id == source_id)) == world.other.id
    )


# ---------------------------------------------------------------------------
# No embedding model
# ---------------------------------------------------------------------------


async def test_without_a_model_search_never_reaches_the_vector_store(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    issue, _chunk = await _issue_chunk(db_session, world, "Keyword gearbox")
    await db_session.commit()

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the vector store was used without an embedding model")

    for name in vectors.__all__:
        if callable(getattr(vectors, name)) and not isinstance(getattr(vectors, name), type):
            monkeypatch.setattr(vectors, name, refuse)

    service = SearchService()
    keyword, _total, _counts = await service.search(db_session, "gearbox", world.admin)
    hybrid, _total, _counts = await service.hybrid_search(db_session, "gearbox", world.admin)
    semantic, total, _ = await service.semantic_search(db_session, "gearbox", world.admin)
    assert [r.id for r in keyword] == [issue]
    assert [r.id for r in hybrid] == [issue]
    assert (semantic, total) == ([], 0)
