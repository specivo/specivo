"""Embedding generation and management service.

Handles:
- Generating embeddings with the bundled local model (or mock for tests)
- Embedding the chunks that have none yet (the Celery task, the import, the backfill)
- Backfilling embeddings for all existing chunks of a model

New chunks are embedded for every model being written (:func:`write_targets`):
the default model and the model being built to replace it, if any.

Chunks themselves are written by :mod:`specivo.services.search_index_service`.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from collections.abc import Awaitable, Callable

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.sql_ids import id_in
from specivo.core.task_limits import raise_if_soft_limit_reached
from specivo.models.attachment import MEETING_CONTAINER
from specivo.models.search import MODEL_BUILDING, EmbeddingModel, SearchChunk, SearchSource
from specivo.schemas.search import SearchSourceType
from specivo.search import vectors
from specivo.services import embedding_fingerprint
from specivo.services import maintenance_jobs as jobs
from specivo.services.embedding_fingerprint import FilesState
from specivo.services.local_embedder import LocalEmbedder, get_local_embedder
from specivo.services.prefix_registry import get_effective_prefix

logger = logging.getLogger(__name__)

#: Texts per encoder call. ONNX memory grows with the batch times its longest text
#: (512 tokens at most): 32 such chunks take some tens of MB of activations.
EMBED_ENCODE_BATCH = 32
#: Chunks per committed batch of the model backfill: a few encoder calls, so a
#: batch's write transaction is short and a failure loses little.
EMBED_BACKFILL_BATCH = 256

#: Seconds the Redis run lock of a model backfill lives without a refresh; refreshed after every batch.
EMBED_BACKFILL_LOCK_TTL = 300

BackfillProgress = Callable[[jobs.JobRun], Awaitable[None]]


class EmbeddingUnavailableError(RuntimeError):
    """The model produced no vectors (its files are gone, or its provider cannot run): a backfill stops."""


async def _still_there(session: AsyncSession, rows: list[tuple[int, list[float]]]) -> list[tuple[int, list[float]]]:
    """The *rows* whose chunk still exists, kept from deletion and moves until the transaction ends.

    ``FOR SHARE``, taken in chunk id order: the embeddings' project copy is
    read from the chunk under that lock (``trg_chunk_embeddings_project``), so
    a chunk cannot move to another project between that read and the commit.
    A move locks its chunks (``FOR NO KEY UPDATE``) in the same order before
    it rewrites them (``search_index_service.lock_moving_chunks`` and
    ``_rescope_sources``), so a move of one batch and an embedding write
    never wait on each other in a cycle.
    """
    if not rows:
        return rows
    stmt = (
        select(SearchChunk.id)
        .where(id_in(SearchChunk.id, [chunk_id for chunk_id, _vector in rows]))
        .order_by(SearchChunk.id)
    )
    present = set((await session.execute(stmt.with_for_update(read=True))).scalars())
    return [row for row in rows if row[0] in present]


async def write_targets(session: AsyncSession) -> list[EmbeddingModel]:
    """The models new and changed chunks are embedded with: the default, and the model being built, if any.

    A model being built (``building``) gets every new chunk while its backfill
    walks the old ones, so it is complete when it is activated. Ordered by id.
    """
    stmt = (
        select(EmbeddingModel)
        .where(or_(EmbeddingModel.is_default.is_(True), EmbeddingModel.state == MODEL_BUILDING))
        .order_by(EmbeddingModel.id)
    )
    models = list((await session.execute(stmt)).scalars())
    if not any(model.state == MODEL_BUILDING for model in models):
        return models
    # A model being built whose drop was asked loses its partitions any moment: write it no more.
    from specivo.services.embedding_model_drop import dropping_ids

    dropping = await dropping_ids(session)
    return [model for model in models if model.is_default or model.id not in dropping]


def backfill_lock_key(model_id: int) -> str:
    """Redis key of the run lock of a model's backfill: one backfill per model at a time."""
    return f"embeddings:backfill:{model_id}"


async def resolve_attachment_project_id(
    session: AsyncSession,
    container_type: str,
    container_id: int,
) -> int | None:
    """Resolve the project_id for an attachment's container.

    Args:
        session: Async DB session.
        container_type: ``"Issue"``, ``"WikiPage"``, ``"Journal"`` or ``"Meeting"``.
        container_id: The container entity's primary key.

    Returns:
        The project ID, or None if the container is not found.
    """
    if container_type == "Issue":
        from specivo.models.issue import Issue

        result = await session.execute(select(Issue.project_id).where(Issue.id == container_id))
        return result.scalar_one_or_none()

    if container_type == "WikiPage":
        from specivo.models.wiki import Wiki, WikiPage

        result = await session.execute(
            select(Wiki.project_id).join(WikiPage, WikiPage.wiki_id == Wiki.id).where(WikiPage.id == container_id)
        )
        return result.scalar_one_or_none()

    if container_type == MEETING_CONTAINER:
        from specivo.models.meeting import Meeting

        return await session.scalar(select(Meeting.project_id).where(Meeting.id == container_id))

    if container_type == "Journal":
        from specivo.models.issue import Issue
        from specivo.models.journal import Journal

        result = await session.execute(
            select(Issue.project_id).join(Journal, Journal.issue_id == Issue.id).where(Journal.id == container_id)
        )
        return result.scalar_one_or_none()

    return None


# Only the bundled local model is supported ("mock" is a deterministic stand-in
# for the tests). A row naming any other provider, such as a hosted one left by
# an older release, is treated like a local model whose files are missing: no
# embeddings, and search falls back to keyword matching.
#
# (model id, provider) pairs already warned about in this process.
_warned_unsupported: set[tuple[int | None, str]] = set()


def is_provider_usable(provider: str, model_name: str) -> bool:
    """Whether a model with this provider can embed in this process right now.

    A local model needs its ONNX and tokenizer files; the mock provider (tests)
    always works; any other provider is not supported.
    """
    if provider == "local":
        return get_local_embedder(model_name).is_available()
    return provider == "mock"


def warn_unsupported_provider(model: EmbeddingModel) -> None:
    """Log, once per process and model, that *model* names a provider that cannot run."""
    key = (model.id, model.provider)
    if key in _warned_unsupported:
        return
    _warned_unsupported.add(key)
    logger.warning(
        "Embedding model %s uses provider %r, which is not supported; semantic search is off "
        "and search falls back to keyword matching. Only the bundled local model is supported",
        model.name,
        model.provider,
    )


#: Seconds between two warnings that a local model's files are missing, per model.
_MISSING_WARN_SECONDS = 60.0
_missing_warned_at: dict[str, float] = {}


def _warn_model_missing(model_name: str) -> None:
    """Warn that *model_name*'s files are missing, at most once a minute per model (every query asks)."""
    now = time.monotonic()
    if now - _missing_warned_at.get(model_name, -_MISSING_WARN_SECONDS) < _MISSING_WARN_SECONDS:
        return
    _missing_warned_at[model_name] = now
    logger.warning("Local embedding model %r is not available (missing ONNX/tokenizer files)", model_name)


def _local_embedder(model: EmbeddingModel) -> LocalEmbedder | None:
    """The local embedder of *model*, or None (warned) when its files are missing or no longer its own."""
    embedder = get_local_embedder(model.model_name)
    if not embedder.is_available():
        _warn_model_missing(model.model_name)
        return None
    try:
        embedding_fingerprint.check(model)
    except embedding_fingerprint.FingerprintMismatchError:
        return None
    return embedder


class EmbeddingService:
    """Manages embedding generation and storage."""

    def is_model_usable(self, model: EmbeddingModel) -> bool:
        """Whether *model* can embed in this process: its provider runs here and its files match its fingerprint."""
        if not is_provider_usable(model.provider, model.model_name):
            return False
        if model.provider == "local" and embedding_fingerprint.files_state(model) is FilesState.CHANGED:
            embedding_fingerprint.warn_changed(model)
            return False
        return True

    async def generate_embedding(
        self,
        text: str,
        model: EmbeddingModel,
        *,
        intent: str = "passage",
    ) -> list[float] | None:
        """Generate an embedding vector for text using the specified model.

        Applies the appropriate prefix based on model config and intent before
        generating the embedding. See prefix_registry.py for prefix conventions.

        Args:
            text: Input text to embed.
            model: The EmbeddingModel configuration.
            intent: "passage" for content being indexed, "query" for search queries.

        Returns:
            The embedding vector, or None when the model cannot run here (its
            files are missing or its provider is not supported).

        The local model runs in a worker thread: ONNX Runtime and the tokenizer
        release the GIL while they compute, so the event loop (every other
        request of an API process) keeps going meanwhile, the first call's
        model load included. The mock provider is cheap and stays inline.
        """
        if model.provider == "local":
            return await asyncio.to_thread(self.embed_sync, text, model, intent=intent)
        return self.embed_sync(text, model, intent=intent)

    def embed_sync(self, text: str, model: EmbeddingModel, *, intent: str = "passage") -> list[float] | None:
        """:meth:`generate_embedding` on the calling thread.

        The one place a single text is prefixed and encoded, so the API (in
        local mode) and the embeddings worker's query server (see
        :mod:`specivo.services.query_embedding_server`) embed a query exactly
        the way the indexing path embeds the passages of the same model.
        """
        prefixed_text = self._apply_prefix(text, model, intent)

        if model.provider == "local":
            embedder = _local_embedder(model)
            return None if embedder is None else embedder.encode(prefixed_text)

        if model.provider == "mock":
            return self._mock_embedding(prefixed_text, model.dimensions)

        warn_unsupported_provider(model)
        return None

    def _apply_prefix(self, text: str, model: EmbeddingModel, intent: str) -> str:
        """Prepend the appropriate prefix based on model config and intent.

        Uses DB-stored prefix if set (including empty string for "no prefix").
        Falls back to auto-detection from model_name via the prefix registry.
        """
        passage_prefix, query_prefix = get_effective_prefix(
            model.model_name,
            getattr(model, "passage_prefix", None),
            getattr(model, "query_prefix", None),
        )

        prefix = query_prefix if intent == "query" else passage_prefix
        return f"{prefix}{text}" if prefix else text

    def _mock_embedding(self, text: str, dimensions: int) -> list[float]:
        """Generate a deterministic mock embedding from text hash.

        Uses SHA-256 hash of the text to seed a deterministic vector.
        This ensures the same text always produces the same embedding,
        and different texts produce different (but not semantically meaningful) embeddings.
        """
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        # Generate enough float values from the hash
        values: list[float] = []
        for i in range(dimensions):
            # Use different parts of the hash to generate each dimension
            seed_str = f"{digest}:{i}"
            h = hashlib.md5(seed_str.encode("utf-8")).hexdigest()  # noqa: S324
            # Convert hex to a float in [-1, 1]
            int_val = int(h[:8], 16)
            values.append((int_val / 0xFFFFFFFF) * 2 - 1)

        # Normalize to unit vector
        magnitude = math.sqrt(sum(v * v for v in values))
        if magnitude > 0:
            values = [v / magnitude for v in values]

        return values

    async def get_default_model(self, session: AsyncSession) -> EmbeddingModel | None:
        """Get the default embedding model."""
        result = await session.execute(select(EmbeddingModel).where(EmbeddingModel.is_default.is_(True)).limit(1))
        return result.scalar_one_or_none()

    async def usable_targets(self, session: AsyncSession) -> list[EmbeddingModel]:
        """The models new chunks are embedded with (:func:`write_targets`) that can run here."""
        return [model for model in await write_targets(session) if self.is_model_usable(model)]

    async def _should_skip_comment(
        self,
        session: AsyncSession,
        entity_id: int,
    ) -> bool:
        """Check whether a comment should be skipped based on settings.

        Checks ``search_index_comments`` (global kill switch) and
        ``search_exclude_bot_comments`` (excludes service-account / API-key comments).

        Args:
            session: DB session for looking up the journal.
            entity_id: The journal ID.

        Returns:
            True if the comment should NOT be indexed.
        """
        settings = get_settings()

        if not settings.search_index_comments:
            return True

        if settings.search_exclude_bot_comments:
            from specivo.models.journal import Journal
            from specivo.models.user import User

            result = await session.execute(
                select(Journal.api_key_id, User.is_service_account)
                .join(User, User.id == Journal.user_id)
                .where(Journal.id == entity_id)
            )
            row = result.one_or_none()
            if row is not None:
                api_key_id, is_service_account = row
                if api_key_id is not None or is_service_account:
                    return True

        return False

    async def embed_source(
        self,
        session: AsyncSession,
        source_type: SearchSourceType | str,
        entity_id: int,
        project_id: int,
        chunks: list[str],
        model_id: int | None = None,
    ) -> SearchSource | None:
        """Write a source's chunks, then embed the ones without an embedding, inline.

        Chunks are written whether or not a model can run, so the content is
        keyword-searchable either way. Unchanged chunks keep their embeddings.
        Used by the backfill command; the request path never embeds.

        Args:
            session: Async DB session.
            source_type: One of :class:`SearchSourceType` (``ISSUE``,
                ``WIKI_PAGE``, ``JOURNAL``, ``ATTACHMENT``).
            entity_id: ID of the source entity.
            project_id: Project ID for scoping.
            chunks: List of text chunks.
            model_id: Specific model ID, or None for every model being written (:func:`write_targets`).

        Returns:
            The SearchSource, or None if there are no chunks or indexing is skipped.
        """
        from specivo.services.search_index_service import write_source_chunks

        if not chunks:
            return None

        # Journal (comment) gating: check settings before indexing
        if source_type == SearchSourceType.JOURNAL:  # noqa: SIM102
            if await self._should_skip_comment(session, entity_id):
                return None

        source_type = str(source_type)
        await session.run_sync(
            lambda s: write_source_chunks(s.connection(), source_type, entity_id, project_id, chunks)
        )
        await self.embed_pending(session, [(source_type, entity_id)], model_id=model_id)

        result = await session.execute(
            select(SearchSource).where(SearchSource.source_type == source_type, SearchSource.entity_id == entity_id)
        )
        return result.scalar_one_or_none()

    async def index_source(self, session: AsyncSession, source_type: SearchSourceType | str, entity_id: int) -> int:
        """Rebuild a source's chunks from the database and embed them inline when a model can run.

        Applies the comment settings. Used by bulk callers that run without a
        worker, such as the import pipeline. Returns the number of embeddings written.
        """
        from specivo.services.search_index_service import sync_source_isolated

        source_type = str(source_type)
        await session.run_sync(lambda s: sync_source_isolated(s.connection(), source_type, entity_id))
        return await self.embed_pending(session, [(source_type, entity_id)])

    async def embed_pending(
        self,
        session: AsyncSession,
        sources: list[tuple[str, int]],
        model_id: int | None = None,
    ) -> int:
        """Embed the chunks of *sources* that have no embedding yet, for *model_id* or every write target.

        Without *model_id*, for each model new chunks are written with
        (:func:`write_targets`: the default and the one being built). Idempotent:
        chunks already embedded, and sources that no longer exist, are skipped.
        A model that cannot run here (files missing or changed) is skipped.
        Returns the number of embeddings written.
        """
        if not sources:
            return 0
        if model_id is not None:
            model = await session.get(EmbeddingModel, model_id)
            models = [model] if model is not None and self.is_model_usable(model) else []
        else:
            models = await self.usable_targets(session)
        count = 0
        for model in models:
            for source_type, entity_id in sources:
                stmt = (
                    select(SearchChunk.id, SearchChunk.content)
                    .join(SearchSource, SearchSource.id == SearchChunk.source_id)
                    .where(
                        SearchSource.source_type == source_type,
                        SearchSource.entity_id == entity_id,
                        vectors.lacks_embedding(model.id),
                    )
                    .order_by(SearchChunk.chunk_index)
                )
                rows = [(chunk_id, content) for chunk_id, content in (await session.execute(stmt)).all()]
                count += await self._store_embeddings(session, model, rows)
        return count

    async def generate_embeddings(
        self, texts: list[str], model: EmbeddingModel, *, intent: str = "passage"
    ) -> list[list[float] | None] | None:
        """Embed several texts, at most ``EMBED_ENCODE_BATCH`` per encoder call; one vector (or None) per text.

        The local model encodes each slice in one inference call
        (``LocalEmbedder.encode_batch``). The mock provider goes text by text
        through :meth:`generate_embedding`, which tests replace with vectors of
        their own. None when the model cannot run here.
        """
        if not texts:
            return []
        if model.provider == "local":
            embedder = _local_embedder(model)
            if embedder is None:
                return None
            prefixed = [self._apply_prefix(text, model, intent) for text in texts]
            encoded: list[list[float] | None] = []
            for start in range(0, len(prefixed), EMBED_ENCODE_BATCH):
                encoded.extend(embedder.encode_batch(prefixed[start : start + EMBED_ENCODE_BATCH]))
            return encoded
        if model.provider == "mock":
            return [await self.generate_embedding(text, model, intent=intent) for text in texts]
        warn_unsupported_provider(model)
        return None

    async def _store_embeddings(
        self,
        session: AsyncSession,
        model: EmbeddingModel,
        rows: list[tuple[int, str]],
        *,
        required: bool = False,
    ) -> int:
        """Embed the ``(chunk id, content)`` *rows* and store their vectors in one statement; how many were written.

        No vectors at all, or none of the model's size, write nothing, or raise
        ``EmbeddingUnavailableError`` when *required* (a backfill must not move
        past chunks it did not embed). Chunks deleted while the encoder ran
        (their source was edited) are left out.
        """
        found = await self.generate_embeddings([content for _chunk_id, content in rows], model)
        if not found:
            if required:
                raise EmbeddingUnavailableError(f"Embedding model {model.name} produced no vectors")
            return 0
        kept: list[tuple[int, list[float]]] = []
        for (chunk_id, _content), vector in zip(rows, found, strict=True):
            if vector is None:
                continue
            if len(vector) != model.dimensions:
                # The model's index takes vectors of its size only; one of another size would abort the batch.
                logger.warning(
                    "Embedding model %s returned %d numbers, not %d; chunk %d left unembedded",
                    model.name,
                    len(vector),
                    model.dimensions,
                    chunk_id,
                )
                continue
            kept.append((chunk_id, vector))
        if required and rows and not kept:
            raise EmbeddingUnavailableError(f"Embedding model {model.name} returned no vector of {model.dimensions}")
        kept = await _still_there(session, kept)
        await vectors.upsert_many(session, model.id, kept, replace=False)
        return len(kept)

    async def backfill_model(
        self,
        session: AsyncSession,
        model_id: int,
        batch_size: int = EMBED_BACKFILL_BATCH,
        *,
        restart: bool = False,
        task_id: str | None = None,
        progress: BackfillProgress | None = None,
        requested_by_id: int | None = None,
    ) -> int:
        """Embed every chunk that has no embedding for *model_id*.

        Walks the chunks in id order, *batch_size* at a time, and commits each
        batch on its own together with the job's cursor (``maintenance_jobs``,
        job ``embedding_backfill``, scope ``model:<id>``): the chunks are read
        and that read's transaction ends, the texts are encoded with no
        transaction open, then the vectors and the cursor are written and
        committed. A run that stops (a failure, a dead worker) keeps every
        committed batch, and the next run resumes after the last one;
        *restart* starts from the first chunk instead.
        *progress* is awaited after each batch (the task refreshes its run lock
        there; raising stops the run, keeping what was committed).

        The model's vector storage must exist
        (:func:`specivo.search.vectors.ensure_model_storage`, in a transaction of
        its own: it holds locks that stop content writes until it commits).
        Does nothing when the model cannot run here.

        Returns:
            Number of embeddings written by this run and the runs it resumed.
        """
        model = await self._usable_model(session, model_id)
        if model is None:
            return 0

        async def total() -> tuple[int | None, bool]:
            chunks = await jobs.estimate_rows(session, "search_chunks")
            return max(chunks - await vectors.count_embeddings(session, model.id), 0), True

        run = await jobs.start(
            session,
            jobs.JOB_EMBEDDING_BACKFILL,
            jobs.model_scope(model.id),
            params={},
            restart=restart,
            task_id=task_id,
            total=total,
            requested=jobs.Requested(by_id=requested_by_id),
        )
        await session.commit()
        try:
            while await self._backfill_batch(session, model, run, batch_size):
                if progress is not None:
                    await progress(run)
            in_conversations = await self._backfill_conversations(session, model, run, progress)
        except jobs.STOPPED as exc:
            await jobs.record_failure(session, run, exc)
            raise
        await jobs.finish(session, run)
        await session.commit()

        count = int(run.stats.get("embedded", 0)) + in_conversations
        logger.info(
            "Backfilled %d embeddings for model %s (id=%d)",
            count,
            model.name,
            model.id,
        )
        return count

    async def _backfill_conversations(
        self, session: AsyncSession, model: EmbeddingModel, run: jobs.JobRun, progress: BackfillProgress | None
    ) -> int:
        """The chunks of meetings and chats after those of core content; they need no cursor (what has no vector)."""
        from specivo.services import conversation_embeddings

        async def after_batch() -> None:
            if progress is not None:
                await progress(run)

        return await conversation_embeddings.backfill(session, model, after_batch=after_batch)

    async def _usable_model(self, session: AsyncSession, model_id: int) -> EmbeddingModel | None:
        """The model to backfill, or None (logged) when it is missing or cannot run here."""
        model = (
            await session.execute(select(EmbeddingModel).where(EmbeddingModel.id == model_id))
        ).scalar_one_or_none()
        if model is None:
            logger.error("Embedding model %d not found for backfill", model_id)
            return None
        if not self.is_model_usable(model):
            logger.warning(
                "Embedding model %s cannot run here (missing model files or unsupported provider); nothing embedded",
                model.name,
            )
            return None
        return model

    async def _backfill_batch(
        self, session: AsyncSession, model: EmbeddingModel, run: jobs.JobRun, batch_size: int
    ) -> bool:
        """Embed the next *batch_size* chunks after the run's cursor and commit them; False when none are left.

        Past the task's soft time limit it raises before starting the batch: the one before is committed.
        """
        raise_if_soft_limit_reached()
        last_id = int(run.cursor.get("last_id", 0))
        stmt = select(SearchChunk.id, SearchChunk.content).where(
            SearchChunk.id > last_id, vectors.lacks_embedding(model.id)
        )
        rows = [
            (chunk_id, content)
            for chunk_id, content in await session.execute(stmt.order_by(SearchChunk.id).limit(batch_size))
        ]
        # End the read's transaction before the encoder runs: no snapshot is held while it works.
        await session.commit()
        if not rows:
            return False
        written = await self._store_embeddings(session, model, rows, required=True)
        stats = {**run.stats, "embedded": int(run.stats.get("embedded", 0)) + written}
        await jobs.advance(session, run, {"last_id": rows[-1][0]}, len(rows), stats)
        await session.commit()
        return True
