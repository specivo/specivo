"""Search query embeddings from the embeddings worker, asked through Valkey.

An API process does not load an embedding model: the model takes several
hundred MB per process, and loading it on the first search after a start took
the API past its memory limit. The worker that already holds the model for
indexing (the ``celery-embeddings`` service, or whichever worker consumes
``EMBEDDING_QUEUE``) answers query embeddings too, from a few threads of its
own (:mod:`specivo.services.query_embedding_server`). ``SEARCH_QUERY_EMBEDDER``
picks the path: ``worker`` (the default) or ``local``, which embeds in the
calling process for a setup with no Celery worker. There is no silent switch
from one to the other.

The exchange is a request list and a reply key per request, on the Valkey the
API and the workers already share, so it adds no port, no service and no
credential:

- ``qembed:alive`` is set by every serving thread, with a short expiry. When it
  is absent no worker serves and the API does not wait for one.
- ``qembed:requests`` is a list the API pushes a JSON request to: the model
  (row id, model name, size, prefixes) and the query text. The list expires a
  few seconds after the last push, so a request nobody takes does not keep the
  text.
- ``qembed:reply:<id>`` gets the worker's JSON reply, with a short expiry; the
  API waits on it (``BLPOP``) until ``SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS``.

The worker embeds with :meth:`EmbeddingService.embed_sync`, the code the
indexing path embeds passages with, so a query gets the same model and the
same prefix (``query: `` for the e5 family) as the stored vectors of that
model. The reply names the model it embedded with, and the API accepts it
only when that is the model row it asked for and the vector has that model's
size, so vectors of two models are never ranked against each other.

When no worker answers in time (down, busy, still loading the model) the
query gets no vector: semantic search returns nothing and hybrid search falls
back to keyword matching, as it does when a model cannot run. A warning says
so in the log, once per change of state and at most once a minute; the query
text is never logged.
"""

from __future__ import annotations

import asyncio
import base64
import enum
import json
import logging
import math
import time
import uuid
from array import array
from dataclasses import dataclass
from typing import Any

import redis.asyncio as redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError

from specivo.core.config import get_settings
from specivo.models.search import EmbeddingModel
from specivo.services.embedding_service import EmbeddingService

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
ALIVE_KEY = "qembed:alive"
REQUESTS_KEY = "qembed:requests"
REPLY_PREFIX = "qembed:reply:"
#: Seconds the request list outlives its last push when nobody takes from it.
REQUEST_LIST_GRACE_SECONDS = 5
#: Requests one API process may have waiting at once; past that a search does not wait.
MAX_WAITING_REQUESTS = 16
#: Seconds a search waits for a free slot among those before it falls back.
SLOT_WAIT_SECONDS = 0.05
#: Seconds between two warnings about the same state.
WARN_INTERVAL_SECONDS = 60.0


# ---------------------------------------------------------------------------
# Wire format (shared with the worker side)
# ---------------------------------------------------------------------------


def pack_vector(vector: list[float]) -> str:
    """*vector* as base64 float32, the precision pgvector stores it at."""
    return base64.b64encode(array("f", vector).tobytes()).decode("ascii")


def unpack_vector(value: str | bytes, dimensions: int) -> list[float] | None:
    """The vector :func:`pack_vector` made, or None when it is unreadable or not *dimensions* long."""
    try:
        raw = base64.b64decode(value, validate=True)
        floats = array("f")
        floats.frombytes(raw)
    except ValueError, TypeError:
        return None
    if len(floats) != dimensions:
        return None
    return floats.tolist()


def model_fields(model: EmbeddingModel) -> dict[str, Any]:
    """What a worker needs to embed with *model* exactly as the indexing path does."""
    return {
        "id": model.id,
        "name": model.name,
        "provider": model.provider,
        "model_name": model.model_name,
        "dimensions": model.dimensions,
        "query_prefix": model.query_prefix,
        "passage_prefix": model.passage_prefix,
    }


def build_request(request_id: str, text: str, model: EmbeddingModel, deadline: float) -> str:
    """The JSON request for *text*; the worker drops it once *deadline* (Unix seconds) has passed."""
    return json.dumps(
        {"v": PROTOCOL_VERSION, "id": request_id, "deadline": deadline, "text": text, "model": model_fields(model)}
    )


def parse_reply(raw: str | bytes, model: EmbeddingModel) -> list[float] | None:
    """The vector in a worker's reply, or None when it has none or it is not one of *model*."""
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or "vector" not in data:
        # {"error": ...}: the worker could not embed with this model; it logged why.
        return None
    if (data.get("model_id"), data.get("model_name"), data.get("dimensions")) != (
        model.id,
        model.model_name,
        model.dimensions,
    ):
        logger.warning(
            "The embeddings worker answered a query embedding for another model than %s; the vector is not used",
            model.name,
        )
        return None
    return unpack_vector(data["vector"], model.dimensions)


# ---------------------------------------------------------------------------
# API side
# ---------------------------------------------------------------------------


async def embed_query_text(service: EmbeddingService, text: str, model: EmbeddingModel) -> list[float] | None:
    """The query embedding of *text* by *model*, where ``SEARCH_QUERY_EMBEDDER`` says to compute it.

    A local model goes to the embeddings worker unless the setting is
    ``local``; the mock provider (tests) and the unsupported ones stay with
    :meth:`EmbeddingService.generate_embedding`. None when no vector came.
    """
    if model.provider == "local" and get_settings().search_query_embedder == "worker":
        return await embed_via_worker(text, model)
    return await service.generate_embedding(text, model, intent="query")


class _Outcome(enum.StrEnum):
    OK = "ok"
    NO_WORKER = "no_worker"
    TIMEOUT = "timeout"
    BUSY = "busy"
    ERROR = "error"


_WARNINGS = {
    _Outcome.NO_WORKER: (
        "No embeddings worker answers search query embeddings (is the celery-embeddings service running? "
        "SEARCH_QUERY_EMBEDDER=local embeds in the API instead); semantic search is off and search falls "
        "back to keyword matching"
    ),
    _Outcome.TIMEOUT: (
        "The embeddings worker did not answer a search query embedding within %.1f s (busy, or still "
        "loading the model); search fell back to keyword matching"
    ),
    _Outcome.BUSY: (
        "Too many search query embeddings are waiting for the embeddings worker; search fell back to keyword matching"
    ),
    _Outcome.ERROR: "Could not ask the embeddings worker for a search query embedding (%s); search fell back to "
    "keyword matching",
}


@dataclass
class _Health:
    """The last outcome, so a warning is logged when the state changes, and at most once a minute."""

    state: _Outcome = _Outcome.OK
    warned_at: float = 0.0

    def report(self, outcome: _Outcome, *args: object) -> None:
        previous, self.state = self.state, outcome
        if outcome is _Outcome.OK:
            if previous is not _Outcome.OK:
                logger.info("The embeddings worker answers search query embeddings again")
            return
        now = time.monotonic()
        if outcome is previous and now - self.warned_at < WARN_INTERVAL_SECONDS:
            return
        self.warned_at = now
        logger.warning(_WARNINGS[outcome], *args)


_health = _Health()
_client: redis.Redis | None = None
_client_loop: asyncio.AbstractEventLoop | None = None


def _relay_client() -> redis.Redis:
    """A client of its own, bound to the running loop (see ``specivo.core.redis.get_redis``).

    Each waiting search holds a connection in ``BLPOP``, so they do not come
    from the shared pool, which they could drain. The pool's size bounds the
    waiting searches; one more waits :data:`SLOT_WAIT_SECONDS` for a slot and
    then falls back.
    """
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client_loop is not loop:
        pool = redis.BlockingConnectionPool.from_url(
            get_settings().redis_url,
            decode_responses=True,
            max_connections=MAX_WAITING_REQUESTS,
            timeout=SLOT_WAIT_SECONDS,
        )
        _client = redis.Redis(connection_pool=pool)
        _client_loop = loop
    return _client


async def embed_via_worker(text: str, model: EmbeddingModel) -> list[float] | None:
    """Ask the embeddings worker for the query embedding of *text* by *model*; None when none came in time."""
    timeout = get_settings().search_query_embedding_timeout_seconds
    request_id = uuid.uuid4().hex
    reply_key = REPLY_PREFIX + request_id
    client = _relay_client()
    try:
        if not await client.exists(ALIVE_KEY):
            _health.report(_Outcome.NO_WORKER)
            return None
        payload = build_request(request_id, text, model, time.time() + timeout)
        async with client.pipeline(transaction=False) as pipe:
            pipe.lpush(REQUESTS_KEY, payload)
            pipe.expire(REQUESTS_KEY, math.ceil(timeout) + REQUEST_LIST_GRACE_SECONDS)
            await pipe.execute()
        popped = await client.blpop([reply_key], timeout=timeout)
    except RedisConnectionError as exc:
        if "connection available" in str(exc).lower():
            _health.report(_Outcome.BUSY)
        else:
            _health.report(_Outcome.ERROR, type(exc).__name__)
        return None
    except (RedisError, OSError) as exc:
        _health.report(_Outcome.ERROR, type(exc).__name__)
        return None
    if popped is None:
        _health.report(_Outcome.TIMEOUT, timeout)
        return None
    _health.report(_Outcome.OK)
    return parse_reply(popped[1], model)
