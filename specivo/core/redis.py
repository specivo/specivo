"""Redis connection for caching, rate limiting, and pub/sub."""

import asyncio
from typing import Any

import redis.asyncio as redis
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import MaxConnectionsError, RedisError

from specivo.core.config import get_settings
from specivo.core.exceptions import AppError

#: What a Redis call raises when Redis cannot answer: the client's own errors
#: (``ConnectionError``, ``TimeoutError``, ``ResponseError`` all derive from
#: ``RedisError``), a socket error and a timeout. A handler that degrades
#: without Redis catches these and lets anything else (a bug) propagate.
REDIS_ERRORS: tuple[type[Exception], ...] = (RedisError, OSError, TimeoutError)
#: A cached value that cannot be read: Redis unreachable, or JSON in a shape the reader does not expect.
CACHE_READ_ERRORS: tuple[type[Exception], ...] = (*REDIS_ERRORS, ValueError, TypeError, KeyError)

#: The shared pool: at most this many connections per process, and a caller
#: waits this many seconds for a free one before :class:`MaxConnectionsError`
#: (short: a waiting request may already hold a database connection).
POOL_MAX_CONNECTIONS = 50
POOL_WAIT_SECONDS = 1.0
#: A host that stops answering is an outage, not a full pool: connecting and
#: each command give up after these many seconds and free their connection.
SOCKET_CONNECT_TIMEOUT_SECONDS = 2.0
SOCKET_TIMEOUT_SECONDS = 5.0


class _BlockingPool(redis.BlockingConnectionPool):
    """A pool that waits for a free connection, then says it is full.

    redis-py's blocking pool reports a wait that timed out as a plain
    ``ConnectionError``, the same as Redis being down. A full pool is load,
    not an outage: it is raised as :class:`MaxConnectionsError`, so a caller
    that fails open on an outage (the rate limiter) does not fail open under
    load (see :func:`pool_exhausted`).
    """

    async def get_connection(self, *args: Any, **kwargs: Any) -> Any:
        try:
            return await super().get_connection(*args, **kwargs)
        except RedisConnectionError as exc:
            if _is_pool_wait_timeout(exc):
                raise MaxConnectionsError("No Redis connection free in time") from exc
            raise


def _is_pool_wait_timeout(exc: RedisConnectionError) -> bool:
    """The pool's own wait for a free connection timed out (not a connect or socket timeout).

    redis-py raises a plain ``ConnectionError`` from the ``asyncio`` timeout of
    that wait. An OS-level ``ETIMEDOUT`` while connecting is a ``TimeoutError``
    too, but carries an ``errno``: that is an outage.
    """
    cause = exc.__cause__
    return type(exc) is RedisConnectionError and isinstance(cause, TimeoutError) and cause.errno is None


#: The ``AppError`` code of :func:`pool_exhausted`. Auth code re-raises it: a busy
#: server is neither an anonymous visitor nor a bad token.
SERVICE_BUSY = "service_busy"


def pool_exhausted() -> AppError:
    """The error a request gets when every Redis connection is busy: 503, try again shortly."""
    return AppError(
        code=SERVICE_BUSY,
        message="The service is busy. Try again in a moment.",
        status_code=503,
        headers={"Retry-After": "1"},
    )


_redis: Redis | None = None
_redis_loop: asyncio.AbstractEventLoop | None = None


async def get_redis() -> Redis:
    """Return the shared Redis client, creating it on first call.

    The client is backed by a blocking connection pool (``POOL_MAX_CONNECTIONS``;
    a caller waits up to ``POOL_WAIT_SECONDS`` for a free connection).
    Connections are reused across requests — do NOT call ``close()`` per
    request; use ``close_redis()`` only at application shutdown.

    Pooled connections belong to the event loop they were opened on. The API
    server runs one loop, but a Celery worker runs each task in a new loop
    (see ``specivo.tasks._async``), and a connection from a finished loop fails
    with "Event loop is closed". The client is therefore replaced when it is
    asked for from a different loop than the one it was created on. The old
    client is dropped rather than closed, since its loop can no longer run.
    """
    global _redis, _redis_loop
    loop = asyncio.get_running_loop()
    if _redis is None or _redis_loop is not loop:
        settings = get_settings()
        pool = _BlockingPool.from_url(
            settings.redis_url,
            decode_responses=True,
            max_connections=POOL_MAX_CONNECTIONS,
            timeout=POOL_WAIT_SECONDS,
            socket_connect_timeout=SOCKET_CONNECT_TIMEOUT_SECONDS,
            socket_timeout=SOCKET_TIMEOUT_SECONDS,
        )
        _redis = Redis.from_pool(pool)
        _redis_loop = loop
    return _redis


async def close_redis() -> None:
    """Close the Redis connection pool. Called from the lifespan shutdown hook."""
    global _redis, _redis_loop
    if _redis is not None:
        await _redis.aclose()
        _redis = None
        _redis_loop = None
