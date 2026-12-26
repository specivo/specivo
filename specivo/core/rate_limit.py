"""Redis-backed sliding window rate limiter.

Uses Redis sorted sets (ZSET) to implement a sliding window algorithm:
- Each request adds an entry scored by the current timestamp (microseconds).
- Entries older than the window are removed before each check.
- The count of remaining entries determines whether the request is allowed.

Fail-open on a Redis outage, on purpose: if Redis cannot answer (a
connection, timeout or protocol error, see ``REDIS_ERRORS``) the limiter lets
the request through and logs a warning, so an outage of the cache does not
take the whole service down with it. A full connection pool is load, not an
outage: ``MaxConnectionsError`` refuses the request with 503 (see
:func:`specivo.core.redis.pool_exhausted`). Anything else raised while
checking a limit is a bug and propagates: the request fails, it is never
waved through.

Over a limit, the JSON API answers with its JSON error; a web page answers
with a page in the app's layout, still ``429`` with ``Retry-After`` (see
``app_error_handler`` in :mod:`specivo.core.exceptions`).

Usage
-----
Apply to an endpoint as a FastAPI dependency::

    from specivo.core.rate_limit import rate_limit

    @router.post("/login")
    async def login(
        _rl: Annotated[None, Depends(rate_limit("auth_login", max_requests=10, window_seconds=60))],
        ...
    ):
        ...
"""

from __future__ import annotations

import logging
import time
from contextlib import suppress

from fastapi import Request, Response
from redis.exceptions import MaxConnectionsError

from specivo.core.client_ip import get_client_ip
from specivo.core.error_text import describe_error
from specivo.core.exceptions import AppError
from specivo.core.redis import REDIS_ERRORS, pool_exhausted

logger = logging.getLogger(__name__)

# Header names (standard de-facto)
_HEADER_LIMIT = "X-RateLimit-Limit"
_HEADER_REMAINING = "X-RateLimit-Remaining"
_HEADER_RESET = "X-RateLimit-Reset"
_HEADER_RETRY_AFTER = "Retry-After"


class RateLimiter:
    """Sliding window rate limiter backed by a Redis sorted set.

    Key format: ``rl:{key_prefix}:{identifier}``

    The sorted set uses microsecond timestamps as scores so multiple
    requests in the same millisecond do not collide on member names.
    TTL is set to ``window_seconds`` on every write — this caps memory
    consumption even for keys that stop receiving traffic.
    """

    def __init__(self, key_prefix: str, max_requests: int, window_seconds: int) -> None:
        self.key_prefix = key_prefix
        self.max_requests = max_requests
        self.window_seconds = window_seconds

    async def check(self, identifier: str) -> tuple[bool, int, int]:
        """Check whether a request from *identifier* is within the rate limit.

        Returns a 3-tuple:
        - ``allowed`` — True if the request should proceed.
        - ``remaining`` — number of requests still allowed in this window.
        - ``retry_after`` — seconds until the next request is allowed (0 if
          allowed, positive integer if rate limit was exceeded).
        """
        allowed, remaining, retry_after, _entry = await self.acquire(identifier)
        return allowed, remaining, retry_after

    async def acquire(self, identifier: str) -> tuple[bool, int, int, str | None]:
        """:meth:`check`, plus the window entry an allowed request wrote (None when none was).

        Hand the entry to :meth:`release` when the work it paid for is undone.
        """
        from specivo.core.redis import get_redis

        try:
            redis = await get_redis()
        except MaxConnectionsError:
            raise pool_exhausted() from None
        except REDIS_ERRORS as exc:
            logger.warning("Rate limiter: Redis unavailable (%s) — allowing request", describe_error(exc))
            return True, self.max_requests - 1, 0, None

        key = f"rl:{self.key_prefix}:{identifier}"
        now_us = int(time.time() * 1_000_000)  # microseconds for uniqueness
        window_start_us = now_us - (self.window_seconds * 1_000_000)

        try:
            pipe = redis.pipeline()
            # Remove entries older than the sliding window
            pipe.zremrangebyscore(key, "-inf", window_start_us)
            # Count current entries (after removal)
            pipe.zcard(key)
            # Add this request with current timestamp as score and member
            pipe.zadd(key, {str(now_us): now_us})
            # Reset TTL so idle keys expire from Redis automatically
            pipe.expire(key, self.window_seconds + 1)
            results = await pipe.execute()
        except MaxConnectionsError:
            # Every connection busy is load, not an outage: refuse, never lift the limit.
            raise pool_exhausted() from None
        except REDIS_ERRORS as exc:
            logger.warning("Rate limiter: Redis pipeline error (%s) — allowing request", describe_error(exc))
            return True, self.max_requests - 1, 0, None

        count_before = results[1]  # count BEFORE adding the current request

        if count_before >= self.max_requests:
            # Over limit — find the oldest entry to compute retry_after
            try:
                oldest = await redis.zrange(key, 0, 0, withscores=True)
                if oldest:
                    oldest_score_us = int(oldest[0][1])
                    retry_after = max(
                        1,
                        self.window_seconds - int((now_us - oldest_score_us) / 1_000_000),
                    )
                else:
                    retry_after = self.window_seconds
            except REDIS_ERRORS:
                retry_after = self.window_seconds
            # Remove the entry we just added since we're rejecting the request.
            # The refusal stands without it; the entry then expires with the window.
            with suppress(*REDIS_ERRORS):
                await redis.zrem(key, str(now_us))
            return False, 0, retry_after, None

        remaining = self.max_requests - count_before - 1
        return True, max(0, remaining), 0, str(now_us)

    async def release(self, identifier: str, entry: str | None) -> None:
        """Take back the window entry :meth:`acquire` wrote, when its work was undone. Best effort."""
        if entry is None:
            return
        from specivo.core.redis import get_redis

        with suppress(*REDIS_ERRORS, MaxConnectionsError):
            redis = await get_redis()
            await redis.zrem(f"rl:{self.key_prefix}:{identifier}", entry)


def _get_client_ip(request: Request) -> str:
    """The client's address for a per-IP bucket; ``"unknown"`` without a peer.

    See :mod:`specivo.core.client_ip` for when ``X-Forwarded-For`` is trusted.
    """
    return get_client_ip(request) or "unknown"


def rate_limit(key_prefix: str, max_requests: int, window_seconds: int):
    """FastAPI dependency factory for rate limiting.

    Extracts the rate limit identifier:
    - Authenticated requests (``request.state.rate_limit_user_id`` set by
      a prior dependency): uses the user/API-key ID.
    - All other requests: uses the client IP address.

    On limit exceeded: raises ``AppError(429)`` with ``Retry-After`` header.
    On allowed:        adds ``X-RateLimit-*`` headers to the response.

    Example::

        @router.post("/login")
        async def login(
            _rl: Annotated[None, Depends(rate_limit("auth_login", 10, 60))],
            ...
        ):
            ...
    """
    limiter = RateLimiter(key_prefix, max_requests, window_seconds)

    async def _dependency(request: Request, response: Response) -> None:
        await _apply(limiter, request, response)

    return _dependency


async def _apply(limiter: RateLimiter, request: Request, response: Response, identifier: str | None = None) -> None:
    """Check *limiter* for this request, attach the headers, and raise 429 when over.

    ``identifier`` names the bucket; by default it is the authenticated user
    resolved upstream, else the client IP.
    """
    from specivo.core.config import get_settings

    if not get_settings().rate_limit_enabled:
        return
    # Prefer an authenticated user ID if one has been resolved upstream.
    # For auth endpoints (login) we use IP because the user is not yet known.
    if identifier is None:
        user_id: str | None = getattr(request.state, "rate_limit_user_id", None)
        identifier = str(user_id) if user_id else _get_client_ip(request)

    allowed, remaining, retry_after = await limiter.check(identifier)

    # Build rate limit headers
    rl_headers = {
        _HEADER_LIMIT: str(limiter.max_requests),
        _HEADER_REMAINING: str(remaining),
        _HEADER_RESET: str(int(time.time()) + limiter.window_seconds),
    }

    # Always attach informational headers on allowed requests.
    # Set them both on the injected Response (works when the endpoint
    # returns a model) and on request.state (so middleware can copy
    # them onto custom Response objects like JSONResponse).
    for k, v in rl_headers.items():
        response.headers[k] = v
    request.state.rate_limit_headers = dict(rl_headers)

    if not allowed:
        rl_headers[_HEADER_RETRY_AFTER] = str(retry_after)
        # Which limit refused, so a web page can say what was paused
        # (specivo.core.exceptions renders the 429 page from it).
        request.state.rate_limit_bucket = limiter.key_prefix
        raise AppError(
            code="rate_limit_exceeded",
            message=f"Rate limit exceeded. Try again in {retry_after} second(s).",
            status_code=429,
            details={"retry_after": retry_after},
            headers=rl_headers,
        )


async def enforce_rate_limit(
    request: Request,
    response: Response,
    key_prefix: str,
    max_requests: int,
    window_seconds: int,
    *,
    identifier: str | None = None,
) -> None:
    """Apply a rate limit from inside another dependency or an endpoint.

    The check :func:`rate_limit` performs, for callers that cannot declare it
    as a route dependency because whether it applies at all is only known once
    the request's principal has been resolved. The anonymous buckets are the
    reason this exists: they must count anonymous reads only, and declaring
    them on the route would start metering signed-in callers against them too.

    ``identifier`` replaces the default bucket (user, else client IP), for a
    limit that belongs to something else, such as one identity provider.
    """
    await _apply(RateLimiter(key_prefix, max_requests, window_seconds), request, response, identifier)
