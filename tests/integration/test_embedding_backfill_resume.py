"""The model backfill commits batch by batch, resumes after a failure, and encodes many texts per call.

The local model is replaced by a counting stand-in (``encode_batch`` returns a
unit vector per text), so the tests see exactly which texts reach the encoder
and in how many calls. Chunks are written straight into ``search_chunks``.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest
import pytest_asyncio
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from specivo.core.config import get_settings
from specivo.core.lock_namespaces import LockNamespace
from specivo.core.locks import TokenLock, try_advisory_lock
from specivo.core.redis import get_redis
from specivo.models.search import EmbeddingModel, SearchChunk, SearchSource
from specivo.search import vectors
from specivo.services import embedding_service, maintenance_jobs
from specivo.services.embedding_service import (
    EMBED_ENCODE_BATCH,
    EmbeddingService,
    EmbeddingUnavailableError,
    backfill_lock_key,
)
from tests.factories.project import ProjectFactory
from tests.integration.vector_storage import ensure_storage

pytestmark = [pytest.mark.vector_storage, pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

DIMS = 8


@dataclass
class FakeEncoder:
    """Stands in for ``LocalEmbedder``: counts calls, can fail on the n-th one."""

    calls: list[list[str]] = field(default_factory=list)
    fail_on_call: int | None = None

    def is_available(self) -> bool:
        return True

    def encode_batch(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
            raise RuntimeError("encoder crashed")
        return [[1.0] + [0.0] * (DIMS - 1) for _ in texts]

    def encode(self, text: str) -> list[float]:  # pragma: no cover - the backfill must not encode one by one
        raise AssertionError("encoded one text at a time")

    @property
    def texts(self) -> list[str]:
        return [text for call in self.calls for text in call]


@pytest.fixture
def encoder(monkeypatch: pytest.MonkeyPatch) -> FakeEncoder:
    fake = FakeEncoder()
    monkeypatch.setattr(embedding_service, "get_local_embedder", lambda _name: fake)
    return fake


@pytest_asyncio.fixture
async def model(db_session: AsyncSession, encoder: FakeEncoder) -> EmbeddingModel:
    await db_session.execute(update(EmbeddingModel).values(is_default=False))
    row = EmbeddingModel(
        name="ebr-local", provider="local", model_name="ebr-fake", dimensions=DIMS, is_default=True, passage_prefix=""
    )
    db_session.add(row)
    await db_session.commit()
    await ensure_storage(db_session, row)
    return row


async def _chunks(db: AsyncSession, count: int) -> list[int]:
    project = ProjectFactory.build(key="EBRS", name="Backfill resume")
    db.add(project)
    await db.flush()
    source = SearchSource(source_type="issue", entity_id=987_654_001, project_id=project.id)
    db.add(source)
    await db.flush()
    chunks = [SearchChunk(source_id=source.id, chunk_index=i, content=f"ebr chunk {i:03d}") for i in range(count)]
    db.add_all(chunks)
    await db.commit()
    return [chunk.id for chunk in chunks]


async def _embedded(db: AsyncSession, model: EmbeddingModel) -> int:
    return await vectors.count_embeddings(db, model.id)


async def _job(db: AsyncSession, model: EmbeddingModel) -> dict:
    row = await maintenance_jobs.describe(db, maintenance_jobs.JOB_EMBEDDING_BACKFILL, f"model:{model.id}")
    assert row is not None
    return row


async def test_texts_are_encoded_in_batches(db_session, model, encoder):
    await _chunks(db_session, 70)

    written = await EmbeddingService().backfill_model(db_session, model.id, batch_size=50)

    assert written == 70 and await _embedded(db_session, model) == 70
    # Two committed batches (50 + 20 chunks), each encoded EMBED_ENCODE_BATCH texts per call.
    assert EMBED_ENCODE_BATCH == 32
    assert [len(call) for call in encoder.calls] == [32, 18, 20]
    job = await _job(db_session, model)
    assert (job["state"], job["processed"], job["stats"]["embedded"], job["percent"]) == ("done", 70, 70, 100.0)


async def test_a_failure_keeps_the_committed_batches_and_a_rerun_resumes(db_session, model, encoder):
    ids = await _chunks(db_session, 30)
    encoder.fail_on_call = 3  # batches of 10: the third one fails

    with pytest.raises(RuntimeError, match="encoder crashed"):
        await EmbeddingService().backfill_model(db_session, model.id, batch_size=10)

    assert await _embedded(db_session, model) == 20
    job = await _job(db_session, model)
    assert (job["state"], job["processed"], job["cursor"]) == ("failed", 20, {"last_id": ids[19]})
    assert job["error"] == "RuntimeError" and job["resumable"] is True

    encoder.fail_on_call = None
    encoder.calls.clear()
    assert await EmbeddingService().backfill_model(db_session, model.id, batch_size=10) == 30
    # Only the chunks after the cursor reached the encoder.
    assert encoder.texts == [f"ebr chunk {i:03d}" for i in range(20, 30)]
    assert await _embedded(db_session, model) == 30
    job = await _job(db_session, model)
    assert (job["state"], job["processed"], job["attempts"], job["error"]) == ("done", 30, 2, None)


async def test_progress_is_reported_after_each_batch(db_session, model, encoder):
    await _chunks(db_session, 25)
    seen: list[tuple[int, int | None]] = []

    async def progress(run: maintenance_jobs.JobRun) -> None:
        seen.append((run.processed, run.cursor["last_id"]))
        row = await _job(db_session, model)
        assert row["processed"] == run.processed and row["last_batch_at"]

    await EmbeddingService().backfill_model(db_session, model.id, batch_size=10, progress=progress)
    assert [processed for processed, _ in seen] == [10, 20, 25]
    job = await _job(db_session, model)
    assert job["total"] is not None and job["total_is_estimate"] is True and job["started_at"]


async def test_restart_starts_from_the_first_chunk(db_session, model, encoder):
    await _chunks(db_session, 12)
    encoder.fail_on_call = 2
    with pytest.raises(RuntimeError):
        await EmbeddingService().backfill_model(db_session, model.id, batch_size=5)
    encoder.fail_on_call = None
    encoder.calls.clear()

    # Restart drops the unfinished run's cursor; only chunks still lacking an embedding are encoded.
    assert await EmbeddingService().backfill_model(db_session, model.id, batch_size=5, restart=True) == 7
    assert len(encoder.texts) == 7
    assert (await _job(db_session, model))["attempts"] == 1


async def test_nothing_left_to_embed_finishes_at_once(db_session, model, encoder):
    await _chunks(db_session, 3)
    await EmbeddingService().backfill_model(db_session, model.id)
    encoder.calls.clear()
    assert await EmbeddingService().backfill_model(db_session, model.id) == 0
    assert encoder.calls == []


@pytest.fixture
def stub_lifecycle(monkeypatch):
    """The task's steps around the backfill (storage, indexes) for model ids that have no row."""
    from specivo.services import embedding_model_lifecycle

    async def prepared(_session, _model_id):
        return True

    async def finished(*_args, **_kwargs):
        return None

    monkeypatch.setattr(embedding_model_lifecycle, "prepare_backfill", prepared)
    monkeypatch.setattr(embedding_model_lifecycle, "finish_backfill", finished)


@pytest.mark.usefixtures("stub_lifecycle")
class TestTaskLocking:
    async def test_a_second_run_of_the_same_model_does_nothing(self, monkeypatch):
        from specivo.tasks.embeddings import _backfill_async

        called: list[int] = []

        async def backfill(*_args, **_kwargs):
            called.append(1)
            return 0

        monkeypatch.setattr(EmbeddingService, "backfill_model", backfill)
        engine = create_async_engine(get_settings().database_url)
        try:
            async with try_advisory_lock(engine, int(LockNamespace.EMBEDDING_BACKFILL), 987_301) as held:
                assert held
                await _backfill_async("ebr-dup", 987_301)
        finally:
            await engine.dispose()
        assert called == []

    async def test_the_run_passes_its_options_and_releases_its_lock(self, monkeypatch):
        from specivo.tasks.embeddings import _backfill_async

        seen: list[dict] = []

        async def backfill(_self, _session, model_id, **kwargs):
            seen.append({"model_id": model_id, **kwargs})
            await kwargs["progress"](None)  # the heartbeat holds the run lock
            return 0

        monkeypatch.setattr(EmbeddingService, "backfill_model", backfill)
        lock = TokenLock(await get_redis(), backfill_lock_key(987_302))
        assert await lock.acquire("ebr-run", 300)

        await _backfill_async("ebr-run", 987_302, restart=True)

        [call] = seen
        assert (call["model_id"], call["restart"], call["task_id"]) == (987_302, True, "ebr-run")
        assert await lock.holder() is None


async def test_the_mock_provider_still_goes_through_generate_embedding(db_session, encoder, monkeypatch):
    """Tests replace ``generate_embedding`` for the mock provider; the batched path keeps honouring that."""
    mock = EmbeddingModel(name="ebr-mock", provider="mock", model_name="mock-8", dimensions=DIMS)
    texts: list[str] = []

    async def fixed(_self, text, _model, intent="passage"):
        texts.append(text)
        return [0.0] * DIMS

    monkeypatch.setattr(EmbeddingService, "generate_embedding", fixed)
    assert await EmbeddingService().generate_embeddings(["a", "b"], mock) == [[0.0] * DIMS, [0.0] * DIMS]
    assert texts == ["a", "b"] and encoder.calls == []


async def test_a_chunk_deleted_while_encoding_is_left_out(db_session, model, encoder, monkeypatch):
    """A source edited during the encode deletes its chunks: the batch stores the rest instead of failing."""
    ids = await _chunks(db_session, 5)
    original = EmbeddingService.generate_embeddings

    async def deleting(self, texts, model_, **kwargs):
        await db_session.execute(delete(SearchChunk).where(SearchChunk.id == ids[2]))
        await db_session.commit()
        return await original(self, texts, model_, **kwargs)

    monkeypatch.setattr(EmbeddingService, "generate_embeddings", deleting)
    assert await EmbeddingService().backfill_model(db_session, model.id, batch_size=10) == 4
    assert await _embedded(db_session, model) == 4
    assert (await _job(db_session, model))["state"] == "done"


async def test_a_model_that_yields_no_vectors_fails_the_run(db_session, model, encoder, monkeypatch):
    """Model files gone mid-run: the job fails where it stood instead of finishing with nothing embedded."""
    await _chunks(db_session, 5)

    async def nothing(self, texts, model_, **_kwargs):
        return None

    monkeypatch.setattr(EmbeddingService, "generate_embeddings", nothing)
    with pytest.raises(EmbeddingUnavailableError):
        await EmbeddingService().backfill_model(db_session, model.id, batch_size=10)
    job = await _job(db_session, model)
    assert (job["state"], job["processed"], job["error"]) == ("failed", 0, "EmbeddingUnavailableError")


@pytest.mark.usefixtures("stub_lifecycle")
class TestRetry:
    async def test_a_failed_attempt_keeps_the_run_lock_for_its_retry(self, monkeypatch):
        from specivo.tasks.embeddings import _backfill_async

        async def failing(*_args, **_kwargs):
            raise RuntimeError("encoder crashed")

        monkeypatch.setattr(EmbeddingService, "backfill_model", failing)
        lock = TokenLock(await get_redis(), backfill_lock_key(987_303))
        assert await lock.acquire("ebr-retry", 300)
        try:
            with pytest.raises(RuntimeError):
                await _backfill_async("ebr-retry", 987_303, keep_lock_on_error=True)
            assert await lock.holder() == "ebr-retry"
        finally:
            await lock.release("ebr-retry")

    async def test_a_retry_after_another_run_moved_on_does_nothing(self, monkeypatch):
        from specivo.tasks import embeddings as tasks

        called: list[int] = []

        async def backfill(*_args, **_kwargs):
            called.append(1)
            return 0

        monkeypatch.setattr(EmbeddingService, "backfill_model", backfill)
        lock = TokenLock(await get_redis(), backfill_lock_key(987_304))

        # Another run holds the lock now: the retry leaves it alone.
        assert await lock.acquire("ebr-other", 300)
        try:
            await tasks._backfill_async("ebr-mine", 987_304, retrying=True)
            assert called == [] and await lock.holder() == "ebr-other"
        finally:
            await lock.release("ebr-other")

        # The lock is free, but the job is no longer this task's failed run: nothing runs, the lock is freed.
        async def not_mine(_model_id, _token):
            return False

        monkeypatch.setattr(tasks, "_failed_by", not_mine)
        await tasks._backfill_async("ebr-mine", 987_304, retrying=True)
        assert called == [] and await lock.holder() is None

    async def test_a_retry_of_its_own_failed_run_resumes(self, monkeypatch):
        from specivo.tasks import embeddings as tasks

        called: list[dict] = []

        async def backfill(_self, _session, model_id, **kwargs):
            called.append(kwargs)
            return 0

        async def mine(_model_id, token):
            return token == "ebr-mine"

        monkeypatch.setattr(EmbeddingService, "backfill_model", backfill)
        monkeypatch.setattr(tasks, "_failed_by", mine)
        await tasks._backfill_async("ebr-mine", 987_305, retrying=True)
        assert len(called) == 1 and called[0]["restart"] is False
        assert await TokenLock(await get_redis(), backfill_lock_key(987_305)).holder() is None
