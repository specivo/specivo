"""Serving a feed URL: ``GET /calendar/feeds/{token}.ics`` from token to bytes.

:func:`deliver` decides the whole answer, so the route only copies it out:

1. **404** while the instance switch is off, and for a token that is
   malformed, unknown, revoked, or whose owner may no longer use it: one
   :data:`NOT_FOUND` answer for all, byte for byte.
2. **429** with ``Retry-After`` past 60 requests an hour per token (the
   shared sliding-window limiter, keyed by the token's hash, so an unknown
   token is limited exactly like a known one). Skipped when rate limiting is
   off for the instance.
3. The body: from the feed's 60-second cache, or built
   (:func:`specivo.services.ics_service.build_feed`) as the owner now. The
   cache key is the feed's id and its token hash, so a rotated URL never
   reads the old body, and it is read only after the token resolved.
4. **304** when ``If-None-Match`` names the body's ``ETag``. The ETag is an
   HMAC of the body keyed by the token hash: equal bodies of two feeds do not
   share one, and it tells nothing to someone without the URL.

``Cache-Control: private, max-age=900`` on 200 and 304; ``no-store`` on the
refusals. ``last_accessed_at`` is written at most once a minute.

The token itself is never logged here; the log filter of
:mod:`specivo.core.logging` cuts it to its prefix wherever else the URL is
written.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.rate_limit import RateLimiter
from specivo.models.calendar_feed import CalendarFeed
from specivo.models.project import Project
from specivo.services.calendar_feed_service import (
    CalendarFeedService,
    feeds_enabled,
    hash_token,
    well_formed,
)
from specivo.services.ics_service import FeedOptions, build_feed

logger = logging.getLogger(__name__)

MEDIA_TYPE = "text/calendar; charset=utf-8"
CACHE_CONTROL = "private, max-age=900"
CACHE_SECONDS = 60
RATE_LIMIT_BUCKET = "calendar_feed"
RATE_LIMIT_REQUESTS = 60
RATE_LIMIT_WINDOW = 3600

_NO_STORE = {"Cache-Control": "no-store", "Content-Type": "text/plain; charset=utf-8"}
_limiter = RateLimiter(RATE_LIMIT_BUCKET, RATE_LIMIT_REQUESTS, RATE_LIMIT_WINDOW)
_service = CalendarFeedService()


@dataclass(frozen=True, slots=True)
class FeedAnswer:
    """What the route sends: status, body and headers."""

    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)


#: The one answer for every token that does not lead to a feed.
NOT_FOUND = FeedAnswer(404, b"Not Found", dict(_NO_STORE))


def _too_many(retry_after: int) -> FeedAnswer:
    return FeedAnswer(429, b"Too Many Requests", {**_NO_STORE, "Retry-After": str(retry_after)})


def etag_for(feed: CalendarFeed, body: bytes) -> str:
    """The strong ETag of *body* for *feed* (an HMAC keyed by the token hash)."""
    digest = hmac.new(feed.token_hash.encode(), body, hashlib.sha256).hexdigest()
    return f'"{digest[:32]}"'


def _matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    for candidate in if_none_match.split(","):
        value = candidate.strip()
        if value == "*" or value.removeprefix("W/") == etag:
            return True
    return False


def _cache_key(feed: CalendarFeed) -> str:
    return f"ics:feed:{feed.id}:{feed.token_hash}"


async def drop_cache(feed: CalendarFeed) -> None:
    """Forget the cached body of *feed* (for its current token)."""
    try:
        from specivo.core.redis import get_redis

        await (await get_redis()).delete(_cache_key(feed))
    except Exception:  # noqa: BLE001  (a cache that cannot be reached expires on its own within a minute)
        logger.warning("Calendar feed %s: could not drop the cached body", feed.id)


async def _cached(feed: CalendarFeed) -> bytes | None:
    try:
        from specivo.core.redis import get_redis

        text = await (await get_redis()).get(_cache_key(feed))
    except Exception:  # noqa: BLE001  (no cache: build the body)
        return None
    return text.encode() if isinstance(text, str) else None


async def _store(feed: CalendarFeed, body: bytes) -> None:
    try:
        from specivo.core.redis import get_redis

        await (await get_redis()).set(_cache_key(feed), body.decode(), ex=CACHE_SECONDS)
    except Exception:  # noqa: BLE001  (no cache: the next request builds again)
        logger.warning("Calendar feed %s: could not cache the body", feed.id)


async def _allowed(token: str) -> tuple[bool, int]:
    if not get_settings().rate_limit_enabled:
        return True, 0
    allowed, _remaining, retry_after = await _limiter.check(hash_token(token))
    return allowed, retry_after


async def deliver(
    session: AsyncSession, token: str, if_none_match: str | None = None, *, now: datetime | None = None
) -> FeedAnswer:
    """The answer to a request for the feed of *token* (see the module docstring)."""
    if not well_formed(token) or not await feeds_enabled(session):
        return NOT_FOUND
    allowed, retry_after = await _allowed(token)
    if not allowed:
        return _too_many(retry_after)
    resolved = await _service.resolve(session, token)
    if resolved is None:
        return NOT_FOUND
    feed, owner = resolved
    await _service.touch(session, feed, now)
    body = await _cached(feed)
    if body is None:
        project_key = await _project_key(session, feed)
        body = await build_feed(
            session,
            owner,
            _service.scope_of(feed, project_key),
            FeedOptions.from_stored(feed.options),
            name=feed.name,
            now=now,
        )
        await _store(feed, body)
    etag = etag_for(feed, body)
    headers = {"Cache-Control": CACHE_CONTROL, "ETag": etag}
    if _matches(if_none_match, etag):
        return FeedAnswer(304, b"", headers)
    return FeedAnswer(200, body, {**headers, "Content-Type": MEDIA_TYPE})


async def _project_key(session: AsyncSession, feed: CalendarFeed) -> str | None:
    if feed.project_id is None:
        return None
    return await session.scalar(select(Project.key).where(Project.id == feed.project_id))
