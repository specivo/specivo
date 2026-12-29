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

- ``qembed:alive`` is set by every serving thread, with a short expiry, once
  its process can embed with the default model. When it is absent the API
  does not wait.
- ``qembed:requests`` is a list the API pushes a request to: the model it
  searches (row id, model name, size) and the query text. The list is cut to
  :data:`MAX_QUEUED_REQUESTS` and expires a few seconds after the last push.
- ``qembed:reply:<id>`` gets the worker's reply, which expires when the
  request's deadline has passed; the API waits on it (``BLPOP``) until
  ``SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS``.

Requests and replies are sealed with a key derived from ``SECRET_KEY``
(:mod:`specivo.core.secret_box`, purpose ``query-embedding``): the query text
never sits in Valkey (or its append-only file) in the clear, and a client of
Valkey without ``SECRET_KEY`` can neither read queries nor slip a vector in.
A reply names the request it answers.

The worker looks the model up by id in its own database and embeds with
:meth:`EmbeddingService.embed_sync`, the code the indexing path embeds
passages with, so a query gets the same model and the same prefix (``query: ``
for the e5 family) as the stored vectors of that model. The reply names the
model it embedded with, and the API accepts it only when that is the model
row it asked for and the vector has that model's size, so vectors of two
models are never ranked against each other.

When no vector comes back in time (no worker, busy, still loading, an error)
the query gets none: semantic search returns nothing and hybrid search falls
back to keyword matching, as it does when a model cannot run. A warning says
so in the log, once per change of state and at most once a minute; the query
text is never logged.

The deadline a request carries is the API's clock; the worker compares it
with its own, so the API and the workers need synchronised clocks (as they
have on one host).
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
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import redis.asyncio as redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import secret_box
from specivo.core.after_commit import has_uncommitted_work
from specivo.core.config import get_settings
from specivo.core.constants import MAX_QUERY_CHARS
from specivo.core.database import identity_session
from specivo.core.statement_timeout import RequestClass, current_class
from specivo.models.search import EmbeddingModel
from specivo.services.embedding_service import EmbeddingService

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 2
#: ``secret_box`` purpose of the sealed requests and replies.
SEAL_PURPOSE = "query-embedding"
ALIVE_KEY = "qembed:alive"
REQUESTS_KEY = "qembed:requests"
REPLY_PREFIX = "qembed:reply:"
#: Requests the list keeps; older ones are dropped (their callers have stopped waiting).
MAX_QUEUED_REQUESTS = 256
#: Seconds the request list outlives its last push when nobody takes from it.
REQUEST_LIST_GRACE_SECONDS = 5
#: Requests one API process may have waiting at once; past that a search does not wait.
MAX_WAITING_REQUESTS = 16
#: Seconds a search waits for a free slot among those before it falls back.
SLOT_WAIT_SECONDS = 0.05
#: Seconds between two warnings about the same state.
WARN_INTERVAL_SECONDS = 60.0
#: Seconds at most a search waits for the worker while it holds its database
#: connection (an anonymous reader inside its savepoint, a write request).
HELD_CONNECTION_WAIT_SECONDS = 1.0

#: Runs just before the worker is asked; whether the database connection was given back.
BeforeWait = Callable[[], Awaitable[bool]]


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


def seal(message: dict[str, Any]) -> str:
    """*message* as JSON, encrypted and authenticated for the other side."""
    return secret_box.encrypt(json.dumps(message), SEAL_PURPOSE)


def unseal(token: str | bytes) -> dict[str, Any] | None:
    """The message :func:`seal` made, or None when it is not one sealed with this ``SECRET_KEY``."""
    if isinstance(token, bytes):
        token = token.decode("ascii", "replace")
    try:
        message = json.loads(secret_box.decrypt(token, SEAL_PURPOSE))
    except secret_box.SecretUnreadableError, ValueError:
        return None
    return message if isinstance(message, dict) else None


def build_request(request_id: str, text: str, model: EmbeddingModel, deadline: float) -> str:
    """The sealed request for *text*; the worker drops it once *deadline* (Unix seconds) has passed."""
    return seal(
        {
            "v": PROTOCOL_VERSION,
            "id": request_id,
            "deadline": deadline,
            "text": text[:MAX_QUERY_CHARS],
            "model": {"id": model.id, "model_name": model.model_name, "dimensions": model.dimensions},
        }
    )


@dataclass(frozen=True)
class Reply:
    """What a reply gave: a vector, else the reason there is none."""

    vector: list[float] | None
    error: str | None = None


def parse_reply(raw: str | bytes, model: EmbeddingModel, request_id: str) -> Reply:
    """The vector in the worker's reply to *request_id*, when it is one of *model*."""
    data = unseal(raw)
    if data is None or data.get("v") != PROTOCOL_VERSION or data.get("id") != request_id:
        return Reply(None, "unreadable")
    if "error" in data:
        return Reply(None, str(data["error"])[:40])
    if (data.get("model_id"), data.get("model_name"), data.get("dimensions")) != (
        model.id,
        model.model_name,
        model.dimensions,
    ):
        return Reply(None, "other_model")
    vector = unpack_vector(data.get("vector", ""), model.dimensions)
    return Reply(vector, None if vector is not None else "bad_vector")


# ---------------------------------------------------------------------------
# API side
# ---------------------------------------------------------------------------


async def embed_query_text(
    service: EmbeddingService,
    text: str,
    model: EmbeddingModel,
    *,
    before_wait: BeforeWait | None = None,
) -> list[float] | None:
    """The query embedding of *text* by *model*, where ``SEARCH_QUERY_EMBEDDER`` says to compute it.

    A local model goes to the embeddings worker unless the setting is
    ``local``; the mock provider (tests) and the unsupported ones stay with
    :meth:`EmbeddingService.generate_embedding`. *before_wait* runs just
    before the worker is asked (the search hands its database connection
    back there); when it could not, the wait is cut to
    :data:`HELD_CONNECTION_WAIT_SECONDS`. Only the first ``MAX_QUERY_CHARS``
    characters count. None when no vector came.
    """
    text = text[:MAX_QUERY_CHARS]
    if model.provider == "local" and get_settings().search_query_embedder == "worker":
        wait_seconds: float | None = None
        if before_wait is not None and not await before_wait():
            wait_seconds = HELD_CONNECTION_WAIT_SECONDS
        return await embed_via_worker(text, model, wait_seconds=wait_seconds)
    return await service.generate_embedding(text, model, intent="query")


def _holds_writes(session: AsyncSession) -> bool:
    """Whether committing now would write something or start after-commit work early."""
    return bool(session.new or session.dirty or session.deleted) or has_uncommitted_work(session)


async def release_read_connection(session: AsyncSession) -> bool:
    """Hand a read request's database connection back to the pool while the embeddings worker works.

    Commits the read's transaction (``expire_on_commit`` is off, so loaded
    rows stay usable), so a search waiting up to
    ``SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS`` for its vector holds no
    connection; the next statement begins a new transaction with the
    request's statement timeout. Only for a read request (``GET``, a read-only
    MCP tool) outside any savepoint, and only when the transaction has nothing
    to write: no pending or flushed changes and no after-commit work queued.
    Whether the connection was given back.
    """
    if current_class() is not RequestClass.READ or not session.in_transaction():
        return False
    if session.in_nested_transaction() or _holds_writes(session):
        return False
    await session.commit()
    # MCP search still holds the primary authentication and bookkeeping
    # transaction while its read phase uses a separate replica session.
    primary = identity_session(session)
    return primary is session or not primary.in_transaction()


def connection_release(session: AsyncSession) -> BeforeWait:
    """:func:`release_read_connection` for *session*, as a ``before_wait`` hook."""

    async def release() -> bool:
        return await release_read_connection(session)

    return release


class _Outcome(enum.StrEnum):
    OK = "ok"
    NO_WORKER = "no_worker"
    TIMEOUT = "timeout"
    BUSY = "busy"
    REFUSED = "refused"
    TRANSPORT = "transport"


_WARNINGS = {
    _Outcome.NO_WORKER: (
        "No embeddings worker answers search query embeddings (is the celery-embeddings service running, "
        "with the embedding model's files? SEARCH_QUERY_EMBEDDER=local embeds in the API instead); semantic "
        "search is off and search falls back to keyword matching"
    ),
    _Outcome.TIMEOUT: (
        "The embeddings worker did not answer a search query embedding within %.1f s (busy, or still "
        "loading the model); search fell back to keyword matching"
    ),
    _Outcome.BUSY: (
        "Too many search query embeddings are waiting for the embeddings worker; search fell back to keyword matching"
    ),
    _Outcome.REFUSED: (
        "The embeddings worker gave no vector for a search query (%s); search fell back to keyword matching"
    ),
    _Outcome.TRANSPORT: (
        "Could not ask the embeddings worker for a search query embedding (%s); search fell back to keyword matching"
    ),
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
    then falls back. Socket timeouts bound a Valkey that stops answering.
    """
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client_loop is not loop:
        settings = get_settings()
        pool = redis.BlockingConnectionPool.from_url(
            settings.redis_url,
            decode_responses=True,
            max_connections=MAX_WAITING_REQUESTS,
            timeout=SLOT_WAIT_SECONDS,
            socket_timeout=settings.search_query_embedding_timeout_seconds + 2,
            socket_connect_timeout=1,
        )
        _client = redis.Redis(connection_pool=pool)
        _client_loop = loop
    return _client


async def close_relay() -> None:
    """Close the relay's connections (the API's shutdown); a client of another loop is dropped."""
    global _client, _client_loop
    client, loop = _client, _client_loop
    _client = _client_loop = None
    if client is not None and loop is asyncio.get_running_loop():
        await client.aclose()


async def _exchange(client: redis.Redis, payload: str, reply_key: str, wait_seconds: float) -> Any:
    """Push *payload* when a worker is alive and wait for its reply: the popped item, None, or ``False`` (no worker)."""
    async with client.pipeline(transaction=False) as pipe:
        pipe.exists(ALIVE_KEY)
        pipe.lpush(REQUESTS_KEY, payload)
        pipe.ltrim(REQUESTS_KEY, 0, MAX_QUEUED_REQUESTS - 1)
        pipe.expire(REQUESTS_KEY, math.ceil(wait_seconds) + REQUEST_LIST_GRACE_SECONDS)
        alive, *_ = await pipe.execute()
    if not alive:
        # The sealed request expires with the list.
        return False
    return await client.blpop([reply_key], timeout=wait_seconds)


async def embed_via_worker(
    text: str, model: EmbeddingModel, *, wait_seconds: float | None = None
) -> list[float] | None:
    """Ask the embeddings worker for the query embedding of *text* by *model*; None when none came in time.

    Waits ``SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS``, or *wait_seconds* when that is shorter.
    """
    timeout = get_settings().search_query_embedding_timeout_seconds
    if wait_seconds is not None:
        timeout = min(timeout, wait_seconds)
    request_id = uuid.uuid4().hex
    payload = build_request(request_id, text, model, time.time() + timeout)
    try:
        async with asyncio.timeout(timeout + 1):
            popped = await _exchange(_relay_client(), payload, REPLY_PREFIX + request_id, timeout)
    except TimeoutError, RedisTimeoutError:
        popped = None
    except RedisConnectionError as exc:
        if "connection available" in str(exc).lower():
            _health.report(_Outcome.BUSY)
        else:
            _health.report(_Outcome.TRANSPORT, type(exc).__name__)
        return None
    except (RedisError, OSError) as exc:
        _health.report(_Outcome.TRANSPORT, type(exc).__name__)
        return None
    if popped is False:
        _health.report(_Outcome.NO_WORKER)
        return None
    if popped is None:
        _health.report(_Outcome.TIMEOUT, timeout)
        return None
    reply = parse_reply(popped[1], model, request_id)
    if reply.vector is None:
        _health.report(_Outcome.REFUSED, reply.error)
        return None
    _health.report(_Outcome.OK)
    return reply.vector
