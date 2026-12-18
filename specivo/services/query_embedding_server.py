"""The embeddings worker's side of :mod:`specivo.services.query_embedding_relay`.

A few threads in the worker process that holds the model take query requests
from Valkey and answer them with :meth:`EmbeddingService.embed_sync`, on the
model instance the indexing tasks use, so the process keeps one copy of the
model for both. They run beside the Celery task of the process; ONNX Runtime
releases the GIL while it computes, so a query does not queue behind a whole
indexing batch, though the two share the CPU.

Started by ``specivo.tasks.embeddings`` in each process of a worker that
consumes ``EMBEDDING_QUEUE``. A thread announces itself in ``qembed:alive``
only once the warm-up says the default model can run here (and, in the
worker that embeds nothing else, has loaded it), so the API does not send
queries that would fail or time out; the warm-up is retried every
:data:`WARM_UP_RETRY_SECONDS` until it does.

The model is looked up by id in this worker's own database
(:class:`ModelDirectory`), never taken from the request, and only the
providers the server was started with are served (the local model in
production). The request names the model the API searches; when that is not
the row this worker knows, the reply says so. A request whose deadline has
passed is dropped, since nobody waits for it any more. The query text is
never logged.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import MAX_QUERY_CHARS
from specivo.models.search import EmbeddingModel
from specivo.services.query_embedding_relay import (
    ALIVE_KEY,
    PROTOCOL_VERSION,
    REPLY_PREFIX,
    REQUESTS_KEY,
    pack_vector,
    seal,
    unseal,
)

logger = logging.getLogger(__name__)

#: Threads that answer queries in one worker process.
SERVER_THREADS = 2
#: Seconds one wait for a request lasts; the alive key is refreshed between two waits.
POLL_SECONDS = 5
#: Seconds the alive key lives without a refresh.
ALIVE_TTL_SECONDS = 15
#: Seconds to wait after a failure before trying again.
RETRY_SECONDS = 2.0
#: Seconds between two warm-ups while the default model cannot run here.
WARM_UP_RETRY_SECONDS = 60.0
#: Seconds a looked-up model row is used before it is read again.
MODEL_CACHE_SECONDS = 60.0
#: Seconds between two warnings about requests this worker cannot read.
DROP_WARN_SECONDS = 60.0
#: Seconds the worker's own database lookups may take to connect, and per statement.
LOOKUP_TIMEOUT_SECONDS = 5
#: Providers served in production: the bundled local model.
SERVED_PROVIDERS = frozenset({"local"})
_MODEL_NAME = re.compile(r"^[A-Za-z0-9._-]{1,200}$")

Embed = Callable[..., list[float] | None]
ResolveModel = Callable[[int], EmbeddingModel | None]


@dataclass(frozen=True)
class QueryRequest:
    """One decoded request: the text and the model the API searches."""

    request_id: str
    deadline: float
    text: str
    model_id: int
    model_name: str
    dimensions: int

    @property
    def reply_key(self) -> str:
        return REPLY_PREFIX + self.request_id

    def reply_ttl(self, now: float) -> int:
        """Seconds the reply is kept: until the caller's deadline has passed."""
        return max(1, math.ceil(self.deadline - now) + 1)


def parse_request(raw: str | bytes) -> QueryRequest | None:
    """The request in *raw*, or None when it is not sealed with this ``SECRET_KEY`` or not one this version reads."""
    data = unseal(raw)
    if data is None or data.get("v") != PROTOCOL_VERSION:
        return None
    try:
        model = data["model"]
        request = QueryRequest(
            request_id=str(data["id"]),
            deadline=float(data["deadline"]),
            text=str(data["text"]),
            model_id=int(model["id"]),
            model_name=str(model["model_name"]),
            dimensions=int(model["dimensions"]),
        )
    except ValueError, TypeError, KeyError, AttributeError:
        return None
    if (
        len(request.text) > MAX_QUERY_CHARS
        or not _MODEL_NAME.fullmatch(request.model_name)
        or not 0 < request.dimensions <= 16000
        or not re.fullmatch(r"[0-9a-f]{32}", request.request_id)
    ):
        return None
    return request


def answer(
    request: QueryRequest,
    embed: Embed,
    resolve_model: ResolveModel,
    providers: frozenset[str] = SERVED_PROVIDERS,
) -> dict[str, Any]:
    """The reply to *request*: the vector and the model it came from, or an error code."""
    from specivo.services.search_index_service import describe_error

    def error(code: str) -> dict[str, Any]:
        return {"v": PROTOCOL_VERSION, "id": request.request_id, "error": code}

    model = resolve_model(request.model_id)
    if model is None:
        return error("unknown_model")
    if (model.model_name, model.dimensions) != (request.model_name, request.dimensions):
        return error("other_model")
    if model.provider not in providers:
        return error("unsupported_provider")
    try:
        vector = embed(request.text, model, intent="query")
    except Exception as exc:  # a broken model answers an error, never stops the thread  # noqa: BLE001
        logger.warning("Embedding a search query with model %s failed: %s", model.name, describe_error(exc))
        return error("failed")
    if vector is None:
        return error("unavailable")
    if len(vector) != model.dimensions:
        return error("wrong_size")
    return {
        "v": PROTOCOL_VERSION,
        "id": request.request_id,
        "model_id": model.id,
        "model_name": model.model_name,
        "dimensions": model.dimensions,
        "vector": pack_vector(vector),
    }


# ---------------------------------------------------------------------------
# The worker's own database
# ---------------------------------------------------------------------------


def run_with_session(work: Callable[[Any], Any]) -> Any:
    """Run ``await work(session)`` on a session of its own, from a thread with no event loop.

    A plain ``NullPool`` engine made and disposed for the call: nothing is
    shared with the Celery task of the process or its loop. Connecting and
    each statement are bounded by :data:`LOOKUP_TIMEOUT_SECONDS`, so a stuck
    database holds a serving thread for seconds, not for good.
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from specivo.core.config import get_settings

    async def main() -> Any:
        engine = create_async_engine(
            get_settings().database_url,
            poolclass=NullPool,
            hide_parameters=True,
            connect_args={"timeout": LOOKUP_TIMEOUT_SECONDS, "command_timeout": LOOKUP_TIMEOUT_SECONDS},
        )
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                return await work(session)
        finally:
            await engine.dispose()

    return asyncio.run(main())


class ModelDirectory:
    """Embedding model rows by id, read from the database and kept for :data:`MODEL_CACHE_SECONDS`."""

    def __init__(self, fetch: Callable[[int], EmbeddingModel | None] | None = None) -> None:
        self._fetch = fetch or self._fetch_from_database
        self._rows: dict[int, tuple[float, EmbeddingModel | None]] = {}
        self._lock = threading.Lock()

    def get(self, model_id: int) -> EmbeddingModel | None:
        now = time.monotonic()
        with self._lock:
            cached = self._rows.get(model_id)
            if cached is not None and now - cached[0] < MODEL_CACHE_SECONDS:
                return cached[1]
            row = self._fetch(model_id)
            self._rows[model_id] = (now, row)
            return row

    @staticmethod
    def _fetch_from_database(model_id: int) -> EmbeddingModel | None:
        async def load(session: AsyncSession) -> EmbeddingModel | None:
            return await session.get(EmbeddingModel, model_id)

        row: EmbeddingModel | None = run_with_session(load)
        return row


# ---------------------------------------------------------------------------
# The threads
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ServerOptions:
    """How a :class:`QueryEmbeddingServer` runs.

    Attributes:
        warm_up: Whether the default model can run here (loading it, when the worker
            should); the threads serve once it says so. None: serve at once.
        threads: How many requests are answered at once.
        poll_seconds: How long one wait for a request lasts (and so how soon a stop takes effect).
        providers: The providers whose models are served.
    """

    warm_up: Callable[[], bool] | None = None
    threads: int = SERVER_THREADS
    poll_seconds: int = POLL_SECONDS
    providers: frozenset[str] = SERVED_PROVIDERS


class QueryEmbeddingServer:
    """Threads that answer query embedding requests until :meth:`stop`.

    Args:
        redis_url: The Valkey the API sends requests to.
        embed: ``embed(text, model, intent="query")``, normally :meth:`EmbeddingService.embed_sync`.
        resolve_model: The model row for an id (normally :meth:`ModelDirectory.get`).
        options: Warm-up, threads, poll and providers (:class:`ServerOptions`).
    """

    def __init__(
        self, redis_url: str, embed: Embed, resolve_model: ResolveModel, options: ServerOptions | None = None
    ) -> None:
        options = options or ServerOptions()
        self._redis_url = redis_url
        self._embed = embed
        self._resolve_model = resolve_model
        self._warm_up = options.warm_up
        self._thread_count = options.threads
        self._poll_seconds = options.poll_seconds
        self._providers = options.providers
        self._stopping = threading.Event()
        self._ready = threading.Event()
        self._threads: list[threading.Thread] = []
        self._drop_warned_at: float | None = None

    def start(self) -> None:
        """Warm up in the background, then serve; returns at once."""
        self._threads = [
            threading.Thread(target=self._run, name=f"query-embedding-{n}", daemon=True)
            for n in range(self._thread_count)
        ]
        threading.Thread(target=self._prepare, name="query-embedding-warm-up", daemon=True).start()
        for thread in self._threads:
            thread.start()

    def stop(self, timeout: float | None = None) -> None:
        """Ask the threads to stop; wait for them up to *timeout* seconds in all (they stop within a poll)."""
        self._stopping.set()
        self._ready.set()
        deadline = None if timeout is None else time.monotonic() + timeout
        for thread in self._threads:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            thread.join(remaining)

    def _prepare(self) -> None:
        from specivo.services.search_index_service import describe_error

        warned = False
        while self._warm_up is not None and not self._stopping.is_set():
            try:
                if self._warm_up():
                    break
                reason = "the default embedding model cannot run here (no model, or its files are missing)"
            except Exception as exc:  # retried: the database may still be starting  # noqa: BLE001
                reason = describe_error(exc)
            if not warned:
                logger.info("Not answering search query embeddings yet: %s; checking again every minute", reason)
                warned = True
            self._stopping.wait(WARM_UP_RETRY_SECONDS)
        if self._stopping.is_set():
            return
        self._ready.set()
        logger.info("Answering search query embeddings for the API")

    def _run(self) -> None:
        from specivo.services.search_index_service import describe_error

        self._ready.wait()
        client: redis.Redis | None = None
        while not self._stopping.is_set():
            try:
                if client is None:
                    client = redis.Redis.from_url(
                        self._redis_url,
                        decode_responses=True,
                        socket_timeout=self._poll_seconds + 10,
                        socket_connect_timeout=5,
                    )
                self.serve_once(client)
                continue
            except (RedisError, OSError) as exc:
                logger.warning("Query embedding server lost Valkey (%s); retrying", type(exc).__name__)
            except Exception as exc:  # a thread that dies stops answering for good  # noqa: BLE001
                logger.warning("Query embedding server failed (%s); retrying", describe_error(exc))
            if client is not None:
                client.close()
            client = None
            self._stopping.wait(RETRY_SECONDS)
        if client is not None:
            client.close()

    def _warn_unreadable(self) -> None:
        """Warn about an unreadable request, at most once per :data:`DROP_WARN_SECONDS` (threads may race; harmless)."""
        now = time.monotonic()
        if self._drop_warned_at is not None and now - self._drop_warned_at < DROP_WARN_SECONDS:
            return
        self._drop_warned_at = now
        logger.warning("Dropped a query embedding request this worker cannot read (another SECRET_KEY?)")

    def serve_once(self, client: redis.Redis) -> bool:
        """Refresh the alive key, wait up to a poll for one request and answer it; whether one came."""
        client.set(ALIVE_KEY, "1", ex=ALIVE_TTL_SECONDS)
        popped: Any = client.brpop([REQUESTS_KEY], timeout=self._poll_seconds)
        if popped is None:
            return False
        request = parse_request(popped[1])
        if request is None:
            self._warn_unreadable()
            return True
        now = time.time()
        if request.deadline < now:
            logger.debug("Dropped a query embedding request whose caller stopped waiting")
            return True
        reply = seal(answer(request, self._embed, self._resolve_model, self._providers))
        pipe = client.pipeline(transaction=False)
        pipe.rpush(request.reply_key, reply)
        pipe.expire(request.reply_key, request.reply_ttl(time.time()))
        pipe.execute()
        return True
