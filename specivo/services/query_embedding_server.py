"""The embeddings worker's side of :mod:`specivo.services.query_embedding_relay`.

A few threads in the worker process that holds the model take query requests
from Valkey and answer them with :meth:`EmbeddingService.embed_sync`, on the
model instance the indexing tasks use, so the process keeps one copy of the
model for both. They run beside the Celery task that may be embedding a
backfill: ONNX Runtime releases the GIL while it computes, so a query does
not wait for the batch.

Started by ``specivo.tasks.embeddings`` in each process of a worker that
consumes ``EMBEDDING_QUEUE``. A thread announces itself in
``qembed:alive`` only once the default model is loaded, so the API does not
send queries that would time out behind the first load.

Only the request's model is used, and only the local model (or the tests'
mock): the reply names the model so the API can check it. A request whose
deadline has passed is dropped, since nobody waits for it any more. The
query text is never logged.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import redis
from redis.exceptions import RedisError

from specivo.models.search import EmbeddingModel
from specivo.services.query_embedding_relay import (
    ALIVE_KEY,
    PROTOCOL_VERSION,
    REPLY_PREFIX,
    REQUESTS_KEY,
    pack_vector,
)

logger = logging.getLogger(__name__)

#: Threads that answer queries in one worker process.
SERVER_THREADS = 2
#: Seconds one wait for a request lasts; the alive key is refreshed between two waits.
POLL_SECONDS = 5
#: Seconds the alive key lives without a refresh.
ALIVE_TTL_SECONDS = 15
#: Seconds a reply waits to be taken before it expires.
REPLY_TTL_SECONDS = 30
#: Seconds to wait after Valkey failed before trying again.
RETRY_SECONDS = 2.0
#: Providers a worker embeds queries with.
_SERVED_PROVIDERS = frozenset({"local", "mock"})

Embed = Callable[..., list[float] | None]


@dataclass(frozen=True)
class QueryRequest:
    """One decoded request."""

    request_id: str
    deadline: float
    text: str
    model: EmbeddingModel

    @property
    def reply_key(self) -> str:
        return REPLY_PREFIX + self.request_id


def parse_request(raw: str | bytes) -> QueryRequest | None:
    """The request in *raw*, or None when it is not one this version reads."""
    try:
        data = json.loads(raw)
        if data.get("v") != PROTOCOL_VERSION:
            return None
        fields = data["model"]
        model = EmbeddingModel(
            id=int(fields["id"]),
            name=str(fields["name"]),
            provider=str(fields["provider"]),
            model_name=str(fields["model_name"]),
            dimensions=int(fields["dimensions"]),
            query_prefix=fields.get("query_prefix"),
            passage_prefix=fields.get("passage_prefix"),
        )
        return QueryRequest(str(data["id"]), float(data["deadline"]), str(data["text"]), model)
    except ValueError, TypeError, KeyError, AttributeError:
        return None


def answer(request: QueryRequest, embed: Embed) -> dict[str, Any]:
    """The reply to *request*: the vector and the model it came from, or an error code."""
    from specivo.services.search_index_service import describe_error

    model = request.model
    if model.provider not in _SERVED_PROVIDERS:
        return {"v": PROTOCOL_VERSION, "error": "unavailable"}
    try:
        vector = embed(request.text, model, intent="query")
    except Exception as exc:  # a broken model answers an error, never stops the thread  # noqa: BLE001
        logger.warning("Embedding a search query with model %s failed: %s", model.name, describe_error(exc))
        return {"v": PROTOCOL_VERSION, "error": "failed"}
    if vector is None:
        return {"v": PROTOCOL_VERSION, "error": "unavailable"}
    if len(vector) != model.dimensions:
        logger.warning(
            "Model %s gave a %d-dimensional query vector, but the model is registered with %d; not answered",
            model.name,
            len(vector),
            model.dimensions,
        )
        return {"v": PROTOCOL_VERSION, "error": "mismatch"}
    return {
        "v": PROTOCOL_VERSION,
        "model_id": model.id,
        "model_name": model.model_name,
        "dimensions": model.dimensions,
        "vector": pack_vector(vector),
    }


class QueryEmbeddingServer:
    """Threads that answer query embedding requests until :meth:`stop`.

    Args:
        redis_url: The Valkey the API sends requests to.
        embed: ``embed(text, model, intent="query")``, normally :meth:`EmbeddingService.embed_sync`.
        warm_up: Called once before the first thread announces itself (loads the default model).
        threads: How many requests are answered at once.
        poll_seconds: How long one wait for a request lasts (and so how soon :meth:`stop` takes effect).
    """

    def __init__(
        self,
        redis_url: str,
        embed: Embed,
        warm_up: Callable[[], None] | None = None,
        threads: int = SERVER_THREADS,
        poll_seconds: int = POLL_SECONDS,
    ) -> None:
        self._redis_url = redis_url
        self._embed = embed
        self._warm_up = warm_up
        self._thread_count = threads
        self._poll_seconds = poll_seconds
        self._stopping = threading.Event()
        self._ready = threading.Event()
        self._threads: list[threading.Thread] = []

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
        """Ask the threads to stop and wait up to *timeout* seconds for each (they stop within a poll)."""
        self._stopping.set()
        self._ready.set()
        for thread in self._threads:
            thread.join(timeout)

    def _prepare(self) -> None:
        if self._warm_up is not None:
            try:
                self._warm_up()
            except Exception as exc:  # serve anyway: each request loads what it needs  # noqa: BLE001
                from specivo.services.search_index_service import describe_error

                logger.warning("Could not load the embedding model before serving queries: %s", describe_error(exc))
        self._ready.set()
        logger.info("Answering search query embeddings for the API")

    def _run(self) -> None:
        self._ready.wait()
        client: redis.Redis | None = None
        while not self._stopping.is_set():
            try:
                if client is None:
                    client = redis.Redis.from_url(
                        self._redis_url, decode_responses=True, socket_timeout=self._poll_seconds + 10
                    )
                self.serve_once(client)
            except (RedisError, OSError) as exc:
                logger.warning("Query embedding server lost Valkey (%s); retrying", type(exc).__name__)
                client = None
                self._stopping.wait(RETRY_SECONDS)
        if client is not None:
            client.close()

    def serve_once(self, client: redis.Redis) -> bool:
        """Refresh the alive key, wait up to a poll for one request and answer it; whether one came."""
        client.set(ALIVE_KEY, "1", ex=ALIVE_TTL_SECONDS)
        popped = client.brpop([REQUESTS_KEY], timeout=self._poll_seconds)
        if popped is None:
            return False
        request = parse_request(popped[1])
        if request is None:
            logger.warning("Dropped a query embedding request this worker cannot read")
            return True
        if request.deadline < time.time():
            logger.debug("Dropped a query embedding request whose caller stopped waiting")
            return True
        reply = json.dumps(answer(request, self._embed))
        pipe = client.pipeline(transaction=False)
        pipe.rpush(request.reply_key, reply)
        pipe.expire(request.reply_key, REPLY_TTL_SECONDS)
        pipe.execute()
        return True
