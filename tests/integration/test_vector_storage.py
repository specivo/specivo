"""Vector storage per embedding model: a partition and an HNSW index each, dropped with the model.

- Two models *of the same size* each get their own partition and index, and a
  search with one never ranks the other's vectors: the same chunk carries a
  perfect match in one model and a poor one in the other (planted vectors).
- The nearest-chunk query is answered through the model's own index
  (``EXPLAIN`` on a freshly built index, sequential scans off) and agrees with
  the exact ranking.
- Deleting a model only queues its retire (202, followed at
  ``drop/status/``, backfill refused meanwhile); the default model is
  refused. The retire detaches the partitions concurrently and drops them: no
  ``DELETE`` on the vector tables and no exclusive lock on a parent in the
  statements sent, the other model's storage untouched (serial: it commits).
  A detach interrupted while a transaction still reads the parent leaves the
  partition pending, searches unblocked; the next retire finishes it. The
  end of a detach locks ``search_chunks`` against writes, for at most the
  retire's lock timeout, without deadlock; another model's pending detach is
  finished first. A retire lost with its task is started again by the next
  ``DELETE``; a model made the default mid-retire keeps its row and gets its
  storage back; requests and outcomes are audited; the seed leaves a
  retiring model alone.
- The seed and the backfill wait out a busy lock with growing pauses.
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
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.models.vectors import EntityVector
from specivo.search import vectors
from specivo.services.embedding_service import EmbeddingService
from specivo.services.link_suggestion_service import refresh_vectors
from specivo.services.search_index_service import _rescope_sources
from specivo.services.search_service import SearchService
from specivo.services.security_audit_service import AuditEvent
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


async def test_deleting_a_model_queues_its_retire_and_refuses_the_default(
    db_session: AsyncSession, world: World, admin_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request only records the retire and queues it: the partitions are dropped by the task."""
    from specivo.tasks.vector_storage import drop_embedding_model

    queued: list[tuple[int, ...]] = []
    monkeypatch.setattr(drop_embedding_model, "apply_async", lambda args, **_kw: queued.append(tuple(args)))
    monkeypatch.setattr("specivo.services.embedding_model_lifecycle.task_state", lambda _task_id: "STARTED")
    kept = await _model(db_session, "vst-kept", default=True)
    gone = await _model(db_session, "vst-gone")
    await db_session.commit()

    response = await admin_client.delete(URL.format(id=gone.id))
    assert response.status_code == 202, response.text
    body = response.json()
    assert (body["running"], body["exists"], body["job"]["state"], body["job"]["total"]) == (True, True, "running", 3)
    assert queued == [(gone.id,)]
    assert await _retire_requests(db_session, gone.id) == [("vst-gone", body["task_id"], False)]
    # Nothing dropped in the request.
    assert (await _catalogue(db_session, gone.id))["chunk_embeddings"][0] == "chunk_embeddings"

    # Asked again while it runs: the same retire, not a second task.
    again = await admin_client.delete(URL.format(id=gone.id))
    assert again.status_code == 202, again.text
    assert again.json()["task_id"] == body["task_id"]
    assert queued == [(gone.id,)]

    listed = {m["id"]: m["dropping"] for m in (await admin_client.get("/api/v1/admin/embedding-models/")).json()}
    assert (listed[gone.id], listed[kept.id]) == (True, False)
    status = await admin_client.get(URL.format(id=gone.id) + "drop/status/")
    assert status.status_code == 200, status.text
    assert status.json()["task_id"] == body["task_id"]
    backfill = await admin_client.post(URL.format(id=gone.id) + "backfill/")
    assert backfill.status_code == 409, backfill.text
    assert "embedding_model_dropping" in backfill.text

    # The default model is refused, and keeps its storage.
    response = await admin_client.delete(URL.format(id=kept.id))
    assert response.status_code == 409, response.text
    assert "embedding_model_is_default" in response.text
    assert (await admin_client.get(URL.format(id=kept.id) + "drop/status/")).json()["job"] is None
    assert (await admin_client.get(URL.format(id=999_999) + "drop/status/")).status_code == 404


async def _retire_requests(db: AsyncSession, model_id: int) -> list[tuple[str, str, bool]]:
    """The audited retire requests of *model_id*: model name, task id, whether it was a restart."""
    rows = await db.execute(
        select(SecurityAuditLog.details)
        .where(
            SecurityAuditLog.event_type == AuditEvent.EMBEDDING_MODEL_DROP_REQUESTED.value,
            SecurityAuditLog.resource_id == model_id,
        )
        .order_by(SecurityAuditLog.id)
    )
    return [(d["model_name"], d["task_id"], d["restarted"]) for (d,) in rows]


async def test_a_retire_whose_task_was_lost_is_started_again_by_the_next_delete(
    db_session: AsyncSession, world: World, admin_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job says running, Celery knows no live task and nothing moved for an hour: stale, so restarted."""
    from specivo.tasks.vector_storage import drop_embedding_model

    queued: list[tuple[int, ...]] = []
    monkeypatch.setattr(drop_embedding_model, "apply_async", lambda args, **_kw: queued.append(tuple(args)))
    monkeypatch.setattr("specivo.services.embedding_model_lifecycle.task_state", lambda _task_id: "PENDING")
    model = await _model(db_session, "vst-lost")
    await db_session.commit()

    first = (await admin_client.delete(URL.format(id=model.id))).json()
    assert (first["running"], first["stale"]) == (True, False)
    # Still young: asking again answers with the same retire.
    assert (await admin_client.delete(URL.format(id=model.id))).json()["task_id"] == first["task_id"]

    await db_session.execute(
        text(
            "UPDATE maintenance_jobs SET started_at = now() - interval '2 hours',"
            " last_batch_at = now() - interval '1 hour' WHERE scope = :scope"
        ),
        {"scope": f"model:{model.id}"},
    )
    await db_session.commit()
    status = (await admin_client.get(URL.format(id=model.id) + "drop/status/")).json()
    assert (status["running"], status["stale"]) == (False, True)

    again = await admin_client.delete(URL.format(id=model.id))
    assert again.status_code == 202, again.text
    restarted = again.json()
    assert restarted["task_id"] != first["task_id"]
    assert (restarted["running"], restarted["stale"], restarted["job"]["state"]) == (True, False, "running")
    assert queued == [(model.id,), (model.id,)]
    assert await _retire_requests(db_session, model.id) == [
        ("vst-lost", first["task_id"], False),
        ("vst-lost", restarted["task_id"], True),
    ]


async def test_the_vector_tables_have_no_default_partition(db_session: AsyncSession) -> None:
    """A concurrent detach is refused when the parent has a default partition: they have none."""
    from specivo.core.vector_partitions import has_default_partition

    for table in (vectors.CHUNKS, vectors.ENTITIES):
        assert await has_default_partition(db_session, table) is False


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
                await vectors.drop_model_storage(session, model_id)
                await session.execute(text("DELETE FROM embedding_models WHERE id = :id"), {"id": model_id})
                await session.commit()
        await engine.dispose()


async def _committed_model(engine: Any, name: str) -> int:
    """A model with its vector storage, committed (a concurrent detach sees committed tables only)."""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        model = EmbeddingModel(name=name, provider="mock", model_name=name, dimensions=DIMS)
        session.add(model)
        await session.flush()
        await vectors.ensure_model_storage(session, model)
        await session.commit()
        return int(model.id)


async def _drop_committed(engine: Any, *model_ids: int) -> None:
    async with AsyncSession(engine) as session:
        for model_id in model_ids:
            await vectors.drop_model_storage(session, model_id)
            await session.execute(text("DELETE FROM embedding_models WHERE id = :id"), {"id": model_id})
            await session.execute(
                text("DELETE FROM maintenance_jobs WHERE scope = :scope"), {"scope": f"model:{model_id}"}
            )
        await session.commit()


def _record(engine: Any) -> tuple[list[str], Any]:
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(" ".join(statement.split()))

    sa_event.listen(engine.sync_engine, "before_cursor_execute", record)
    return statements, record


@pytest.mark.serial
async def test_a_retire_detaches_concurrently_drops_and_deletes_the_model() -> None:
    """The task's work: no row-by-row delete, a concurrent detach, the other model's storage untouched."""
    from specivo.services import embedding_model_drop

    engine = create_async_engine(os.environ["DATABASE_URL"])
    kept = gone = 0
    try:
        kept = await _committed_model(engine, "vst-retire-kept")
        gone = await _committed_model(engine, "vst-retire-gone")
        async with AsyncSession(engine) as session:
            row = await session.get(EmbeddingModel, gone)
            assert row is not None
            await embedding_model_drop.start(session, row, "retire-1")
            await session.commit()

        statements, record = _record(engine)
        try:
            assert await embedding_model_drop.run(engine, gone, "retire-1") is True
        finally:
            sa_event.remove(engine.sync_engine, "before_cursor_execute", record)

        assert f"ALTER TABLE chunk_embeddings DETACH PARTITION chunk_embeddings_m{gone} CONCURRENTLY" in statements
        assert f"ALTER TABLE entity_vectors DETACH PARTITION entity_vectors_m{gone} CONCURRENTLY" in statements
        assert f"DROP TABLE IF EXISTS chunk_embeddings_m{gone}" in statements
        assert not [
            s for s in statements if s.upper().startswith(("DELETE FROM CHUNK_EMBEDDINGS", "DELETE FROM ENTITY_V"))
        ]
        assert not [s for s in statements if "ACCESS EXCLUSIVE" in s.upper()]
        async with AsyncSession(engine) as session:
            assert await _catalogue(session, gone) == {
                "chunk_embeddings": (None, None),
                "entity_vectors": (None, None),
            }
            retired = await session.scalar(
                select(SecurityAuditLog.details).where(
                    SecurityAuditLog.event_type == AuditEvent.EMBEDDING_MODEL_DROPPED.value,
                    SecurityAuditLog.resource_id == gone,
                )
            )
            assert retired is not None
            assert (retired["task_id"], retired["autonomous"], sorted(retired["dropped"])) == (
                "retire-1",
                True,
                ["chunk_embeddings", "entity_vectors"],
            )
            assert (await _catalogue(session, kept))["chunk_embeddings"][0] == "chunk_embeddings"
            assert await session.get(EmbeddingModel, gone) is None
            job = await embedding_model_drop.status(session, gone)
            assert job is not None and (job["state"], job["percent"]) == ("done", 100.0)
            # Nothing left: a second run finds no partition.
            assert await vectors.drop_model_storage_concurrently(engine, gone) == []
    finally:
        await _drop_committed(engine, *(m for m in (kept, gone) if m))
        await engine.dispose()


@pytest.mark.serial
async def test_an_interrupted_concurrent_detach_is_finished_by_the_next_retire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transaction reading the parent outlasts the wait: busy, pending, searches unblocked; then FINALIZE."""
    from specivo.core import vector_partitions
    from specivo.core.vector_partitions import PartitionState, VectorStorageBusyError, partition_state

    monkeypatch.setattr(vector_partitions, "RETIRE_LOCK_TIMEOUT", "500ms")
    engine = create_async_engine(os.environ["DATABASE_URL"])
    model_id = 0
    try:
        model_id = await _committed_model(engine, "vst-pending")
        async with engine.connect() as reader:
            await reader.execute(text("SELECT count(*) FROM chunk_embeddings"))  # holds the parent until it ends
            with pytest.raises(VectorStorageBusyError):
                await vector_partitions.retire_partition(engine, vectors.CHUNKS, model_id)
            async with engine.connect() as conn:
                assert await partition_state(conn, vectors.CHUNKS, model_id) is PartitionState.DETACH_PENDING
                # Searches and writes of the parent carry on meanwhile.
                await conn.execute(text("SET LOCAL lock_timeout = '200ms'"))
                await conn.execute(text("SELECT count(*) FROM chunk_embeddings"))
                await conn.rollback()
            await reader.rollback()

        statements, record = _record(engine)
        try:
            assert await vector_partitions.retire_partition(engine, vectors.CHUNKS, model_id) is True
        finally:
            sa_event.remove(engine.sync_engine, "before_cursor_execute", record)
        assert f"ALTER TABLE chunk_embeddings DETACH PARTITION chunk_embeddings_m{model_id} FINALIZE" in statements
        async with engine.connect() as conn:
            assert await partition_state(conn, vectors.CHUNKS, model_id) is PartitionState.MISSING
    finally:
        if model_id:
            await _drop_committed(engine, model_id)
        await engine.dispose()


@pytest.mark.serial
async def test_a_retire_waits_for_a_search_chunks_writer_at_most_the_retire_lock_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The end of a concurrent detach locks ``search_chunks`` against writes (PostgreSQL moves the foreign key).

    A writer in a transaction makes it wait; a writer that comes meanwhile
    waits behind it, never longer than the retire's lock timeout, and no
    deadlock follows. The partition is left pending detach, and the next
    retire, once the writer is done, finishes it.
    """
    from specivo.core import vector_partitions
    from specivo.core.vector_partitions import PartitionState, VectorStorageBusyError, partition_state

    monkeypatch.setattr(vector_partitions, "RETIRE_LOCK_TIMEOUT", "1s")
    engine = create_async_engine(os.environ["DATABASE_URL"])
    model_id = 0
    try:
        model_id = await _committed_model(engine, "vst-writer")
        async with engine.connect() as writer, engine.connect() as late_writer:
            await writer.execute(text("LOCK TABLE search_chunks IN ROW EXCLUSIVE MODE"))  # what an insert takes
            retire = asyncio.create_task(vector_partitions.retire_partition(engine, vectors.CHUNKS, model_id))
            await asyncio.sleep(0.3)
            started = asyncio.get_running_loop().time()
            await late_writer.execute(text("SET LOCAL lock_timeout = '5s'"))
            await late_writer.execute(text("LOCK TABLE search_chunks IN ROW EXCLUSIVE MODE"))
            waited = asyncio.get_running_loop().time() - started
            with pytest.raises(VectorStorageBusyError):
                await retire
            await late_writer.rollback()
            assert waited < 1.5, waited
            async with engine.connect() as conn:
                assert await partition_state(conn, vectors.CHUNKS, model_id) is PartitionState.DETACH_PENDING
            await writer.rollback()

        assert await vector_partitions.retire_partition(engine, vectors.CHUNKS, model_id) is True
        async with engine.connect() as conn:
            assert await partition_state(conn, vectors.CHUNKS, model_id) is PartitionState.MISSING
    finally:
        if model_id:
            await _drop_committed(engine, model_id)
        await engine.dispose()


@pytest.mark.serial
async def test_another_models_pending_detach_is_finished_before_a_concurrent_detach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PostgreSQL detaches one partition of a table concurrently at a time: a stuck one is finished first."""
    from specivo.core import vector_partitions
    from specivo.core.vector_partitions import PartitionState, VectorStorageBusyError, partition_state

    monkeypatch.setattr(vector_partitions, "RETIRE_LOCK_TIMEOUT", "500ms")
    engine = create_async_engine(os.environ["DATABASE_URL"])
    stuck = other = 0
    try:
        stuck = await _committed_model(engine, "vst-stuck")
        other = await _committed_model(engine, "vst-next")
        async with engine.connect() as writer:
            await writer.execute(text("LOCK TABLE search_chunks IN ROW EXCLUSIVE MODE"))
            with pytest.raises(VectorStorageBusyError):
                await vector_partitions.retire_partition(engine, vectors.CHUNKS, stuck)
            await writer.rollback()
        async with engine.connect() as conn:
            assert await partition_state(conn, vectors.CHUNKS, stuck) is PartitionState.DETACH_PENDING

        statements, record = _record(engine)
        try:
            assert await vector_partitions.retire_partition(engine, vectors.CHUNKS, other) is True
        finally:
            sa_event.remove(engine.sync_engine, "before_cursor_execute", record)
        finalize = f"ALTER TABLE chunk_embeddings DETACH PARTITION chunk_embeddings_m{stuck} FINALIZE"
        detach = f"ALTER TABLE chunk_embeddings DETACH PARTITION chunk_embeddings_m{other} CONCURRENTLY"
        assert finalize in statements and detach in statements
        assert statements.index(finalize) < statements.index(detach)
        async with engine.connect() as conn:
            # Finished, not dropped: that is its own retire's work, which the next try does.
            assert await partition_state(conn, vectors.CHUNKS, stuck) is PartitionState.DETACHED
        assert await vector_partitions.retire_partition(engine, vectors.CHUNKS, stuck) is True
    finally:
        await _drop_committed(engine, *(m for m in (stuck, other) if m))
        await engine.dispose()


@pytest.mark.serial
async def test_a_model_made_the_default_during_its_retire_keeps_its_row_and_gets_storage_back(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """By hand, mid-retire: the row is re-read under a lock before the delete, so it is kept, and not silently."""
    from specivo.services import embedding_model_drop

    engine = create_async_engine(os.environ["DATABASE_URL"])
    model_id = 0
    async with AsyncSession(engine) as session:
        defaults = list((await session.scalars(select(EmbeddingModel.id).where(EmbeddingModel.is_default))).all())
    drop = vectors.drop_model_storage_concurrently

    async def drop_then_made_default(engine_: Any, retired: int) -> list[str]:
        dropped = await drop(engine_, retired)
        async with AsyncSession(engine) as session:
            await session.execute(text("UPDATE embedding_models SET is_default = false WHERE is_default"))
            await session.execute(text("UPDATE embedding_models SET is_default = true WHERE id = :id"), {"id": retired})
            await session.commit()
        return dropped

    monkeypatch.setattr(vectors, "drop_model_storage_concurrently", drop_then_made_default)
    try:
        model_id = await _committed_model(engine, "vst-made-default")
        async with AsyncSession(engine) as session:
            row = await session.get(EmbeddingModel, model_id)
            assert row is not None
            await embedding_model_drop.start(session, row, "retire-default")
            await session.commit()

        with caplog.at_level("ERROR", logger=embedding_model_drop.__name__):
            assert await embedding_model_drop.run(engine, model_id, "retire-default") is False
        assert "was made the default while it was being dropped" in caplog.text
        async with AsyncSession(engine) as session:
            assert await session.get(EmbeddingModel, model_id) is not None
            assert (await _catalogue(session, model_id))["chunk_embeddings"][0] == "chunk_embeddings"
            job = await embedding_model_drop.status(session, model_id)
            assert job is not None
            assert (job["state"], job["error"]) == ("failed", "AppError (embedding_model_made_default)")
    finally:
        async with AsyncSession(engine) as session:
            await session.execute(text("UPDATE embedding_models SET is_default = false WHERE is_default"))
            await session.execute(
                text("UPDATE embedding_models SET is_default = true WHERE id = ANY(:ids)"), {"ids": defaults}
            )
            await session.commit()
        if model_id:
            await _drop_committed(engine, model_id)
        await engine.dispose()


# Serial: it drops the bundled model's partitions, which other workers write and read, with the
# blocking test-only retire (ACCESS EXCLUSIVE until the test ends), and deadlocks beside them.
@pytest.mark.serial
async def test_the_seed_leaves_a_retiring_bundled_model_alone(db_session: AsyncSession, world: World) -> None:
    """Neither made the default nor given storage back while an administrator's retire of it runs."""
    from specivo.cli.seed import seed_embedding_model
    from specivo.services import embedding_model_drop

    await db_session.execute(update(EmbeddingModel).values(is_default=False))
    bundled = (
        await db_session.scalars(select(EmbeddingModel).where(EmbeddingModel.name == "multilingual-e5-small"))
    ).one_or_none() or await _model(db_session, "multilingual-e5-small", dims=384)
    await embedding_model_drop.start(db_session, bundled, "retire-bundled")
    await vectors.drop_model_storage(db_session, bundled.id)

    await seed_embedding_model(db_session)

    await db_session.refresh(bundled)
    assert bundled.is_default is False
    assert await _catalogue(db_session, bundled.id) == {
        "chunk_embeddings": (None, None),
        "entity_vectors": (None, None),
    }


async def test_ensure_with_retries_waits_out_a_busy_lock(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two busy tries (each leaving an aborted statement behind), then the storage is created."""
    from sqlalchemy.exc import DBAPIError

    from specivo.core.vector_partitions import VectorStorageBusyError

    model = EmbeddingModel(name="vst-patient", provider="mock", model_name="patient", dimensions=DIMS)
    db_session.add(model)
    await db_session.flush()
    pauses: list[float] = []
    tries: list[int] = []
    original = vectors.ensure_model_storage

    async def busy_twice(
        session: AsyncSession, model_: EmbeddingModel, *, build_index: bool = True, defer_index: bool = False
    ) -> bool:
        tries.append(1)
        if len(tries) <= 2:
            with pytest.raises(DBAPIError):
                await session.execute(text("SELECT 1 / 0"))
            raise VectorStorageBusyError("busy")
        return await original(session, model_, build_index=build_index)

    async def pause(seconds: float) -> None:
        pauses.append(seconds)

    monkeypatch.setattr(vectors, "ensure_model_storage", busy_twice)
    monkeypatch.setattr(vectors, "_sleep", pause)
    assert await vectors.ensure_model_storage_with_retries(db_session, model) is True
    assert pauses == [2.0, 4.0]
    assert (await _catalogue(db_session, model.id))["chunk_embeddings"][0] == "chunk_embeddings"


async def test_ensure_with_retries_gives_up_after_the_last_try(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.core.vector_partitions import VectorStorageBusyError

    model = EmbeddingModel(name="vst-impatient", provider="mock", model_name="impatient", dimensions=DIMS)
    db_session.add(model)
    await db_session.flush()
    pauses: list[float] = []

    async def always_busy(
        session: AsyncSession, model_: EmbeddingModel, *, build_index: bool = True, defer_index: bool = False
    ) -> bool:
        raise VectorStorageBusyError("busy")

    async def pause(seconds: float) -> None:
        pauses.append(seconds)

    monkeypatch.setattr(vectors, "ensure_model_storage", always_busy)
    monkeypatch.setattr(vectors, "_sleep", pause)
    with pytest.raises(VectorStorageBusyError):
        await vectors.ensure_model_storage_with_retries(db_session, model)
    assert pauses == [2.0, 4.0, 8.0, 16.0, 32.0]
    # The transaction is still usable.
    assert await db_session.scalar(text("SELECT 1")) == 1


async def test_analyze_unless_analyzed_skips_parents_that_have_statistics(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(await vectors._has_statistics(db_session, "chunk_embeddings"), bool)
    with_stats = {"chunk_embeddings": True, "entity_vectors": False}

    async def has_statistics(_session: AsyncSession, parent: str) -> bool:
        return with_stats[parent]

    monkeypatch.setattr(vectors, "_has_statistics", has_statistics)
    assert await vectors.analyze(db_session, unless_analyzed=True) == ["entity_vectors"]
    assert await vectors.analyze(db_session) == ["chunk_embeddings", "entity_vectors"]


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
