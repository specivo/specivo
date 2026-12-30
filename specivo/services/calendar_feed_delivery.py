"""Serving a feed URL: ``GET /calendar/feeds/{token}.ics`` from token to bytes.

:func:`deliver` decides the whole answer, so the route only copies it out:

1. **404** while the instance switch is off, and for a token that is
   malformed, unknown, revoked, or whose owner may no longer use it: one
   :data:`NOT_FOUND` answer for all, byte for byte. Every well-formed token
   costs the same two queries (the lookup and the switch), so not even the
   debug query count tells the cases apart.
2. **429** with ``Retry-After``: past 600 requests an hour from one client
   (its IPv4 address or its IPv6 /64, :func:`rate_limit_subject`), checked
   before the lookup (the bucket is the address, so a flood
   of made-up tokens cannot grow the store); and past 60 requests an hour for
   one personal feed, 240 for a project feed (a team shares its URL), checked
   after the lookup (the bucket is the feed's id). Both are skipped when rate
   limiting is off for the instance.
3. The body: from the feed's 60-second cache, or built
   (:func:`specivo.services.ics_service.build_feed`) as the owner now; a
   service account's as the account working for its person
   (``acting_principal.as_account``), as its API key would read: the
   :data:`NOT_FOUND` answer once that person is not active. The
   cache key is the feed's id, its token hash and a short hash of its stored
   name and options (:func:`settings_version`), so a rotated URL never reads
   the old body, and a body built from the options of before a change (by a
   request that ran while the change was not committed yet) is never read
   once the change is; it is read only after the token resolved. Bodies
   carry a generation updated in the transaction that hides a project.
4. **304** when ``If-None-Match`` names the body's ``ETag``. The ETag is an
   HMAC of the body keyed by the token hash: equal bodies of two feeds do not
   share one, and it tells nothing to someone without the URL.

``Cache-Control: private, max-age=900`` on 200 and 304; feeds with request
deadlines are revalidated on every fetch (``private, no-cache``). ``no-store`` on the
refusals. ``last_accessed_at`` is written at most once a minute, after the
body is ready, so the row is not held locked while the feed is built.

The token itself is never logged here; the log filter of
:mod:`specivo.core.logging` cuts it to its prefix wherever else the URL is
written.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.client_ip import rate_limit_subject
from specivo.core.config import get_settings
from specivo.core.error_text import describe_error
from specivo.core.rate_limit import RateLimiter
from specivo.core.redis import REDIS_ERRORS
from specivo.models.calendar_feed import SCOPE_PROJECT, CalendarFeed
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import acting_principal, project_reach
from specivo.services.calendar_feed_service import (
    CalendarFeedService,
    delivery_settings,
    well_formed,
)
from specivo.services.ics_service import FEED_REQUESTS, FeedOptions, build_feed

logger = logging.getLogger(__name__)

MEDIA_TYPE = "text/calendar; charset=utf-8"
CACHE_CONTROL = "private, max-age=900"
CACHE_SECONDS = 60
RATE_LIMIT_BUCKET = "calendar_feed"
RATE_LIMIT_REQUESTS = 60
#: A project feed's URL is shared across a team, each member's client polling it.
PROJECT_LIMIT_BUCKET = "calendar_feed_project"
PROJECT_LIMIT_REQUESTS = 240
RATE_LIMIT_WINDOW = 3600
CLIENT_LIMIT_BUCKET = "calendar_feed_client"
CLIENT_LIMIT_REQUESTS = 600

_NO_STORE = {"Cache-Control": "no-store", "Content-Type": "text/plain; charset=utf-8"}
_limiter = RateLimiter(RATE_LIMIT_BUCKET, RATE_LIMIT_REQUESTS, RATE_LIMIT_WINDOW)
_project_limiter = RateLimiter(PROJECT_LIMIT_BUCKET, PROJECT_LIMIT_REQUESTS, RATE_LIMIT_WINDOW)
_client_limiter = RateLimiter(CLIENT_LIMIT_BUCKET, CLIENT_LIMIT_REQUESTS, RATE_LIMIT_WINDOW)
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


def settings_version(feed: CalendarFeed) -> str:
    """A short hash of what the owner set and the body shows: the feed's name and its stored options."""
    stored = json.dumps({"name": feed.name, "options": feed.options}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(stored.encode()).hexdigest()[:12]


def _cache_key(feed: CalendarFeed) -> str:
    return f"ics:feed:{feed.id}:{feed.token_hash}:{settings_version(feed)}"


def feed_limiter(feed: CalendarFeed) -> RateLimiter:
    """The per-feed limit of *feed*: 240 an hour for a project feed, 60 for a personal one."""
    return _project_limiter if feed.scope == SCOPE_PROJECT else _limiter


async def _redis() -> Any:
    from specivo.core.redis import get_redis

    return await get_redis()


async def drop_cache(feed: CalendarFeed) -> None:
    """Forget the cached body of *feed* (for its current token)."""
    try:
        await (await _redis()).delete(_cache_key(feed))
    except REDIS_ERRORS as exc:  # a cache that cannot be reached expires on its own within a minute
        logger.warning("Calendar feed %s: could not drop the cached body (%s)", feed.id, describe_error(exc))


async def _cached(feed: CalendarFeed, generation: str) -> bytes | None:
    try:
        text = await (await _redis()).get(_cache_key(feed))
    except REDIS_ERRORS:  # no cache: build the body
        return None
    if isinstance(text, str):
        stored_generation, _, body = text.partition("\n")
        if stored_generation == generation:
            return body.encode()
    return None


async def _store(feed: CalendarFeed, body: bytes, generation: str) -> None:
    try:
        await (await _redis()).set(_cache_key(feed), f"{generation}\n{body.decode()}", ex=CACHE_SECONDS)
    except REDIS_ERRORS as exc:  # no cache: the next request builds again
        logger.warning("Calendar feed %s: could not cache the body (%s)", feed.id, describe_error(exc))


async def _allowed(limiter: RateLimiter, identifier: str) -> tuple[bool, int]:
    if not get_settings().rate_limit_enabled:
        return True, 0
    allowed, _remaining, retry_after = await limiter.check(identifier)
    return allowed, retry_after


async def deliver(
    session: AsyncSession,
    token: str,
    if_none_match: str | None = None,
    *,
    client: str | None = None,
    now: datetime | None = None,
) -> FeedAnswer:
    """The answer to a request from address *client* for the feed of *token* (see the module docstring)."""
    if not well_formed(token):
        return NOT_FOUND
    allowed, retry_after = await _allowed(_client_limiter, rate_limit_subject(client or "unknown"))
    if not allowed:
        return _too_many(retry_after)
    resolved = await _service.resolve(session, token)
    enabled, generation = await delivery_settings(session)
    if resolved is None or not enabled:
        return NOT_FOUND
    feed, owner = resolved
    allowed, retry_after = await _allowed(feed_limiter(feed), str(feed.id))
    if not allowed:
        return _too_many(retry_after)
    # Chat membership and request state can change independently of the feed.
    cacheable = FEED_REQUESTS not in FeedOptions.from_stored(feed.options).kinds
    body = await _body(session, feed, owner, now, generation, cacheable=cacheable)
    if body is None:
        return NOT_FOUND
    await _service.touch(session, feed, now)
    etag = etag_for(feed, body)
    headers = {"Cache-Control": CACHE_CONTROL if cacheable else "private, no-cache", "ETag": etag}
    if _matches(if_none_match, etag):
        return FeedAnswer(304, b"", headers)
    return FeedAnswer(200, body, {**headers, "Content-Type": MEDIA_TYPE})


async def _body(
    session: AsyncSession, feed: CalendarFeed, owner: User, now: datetime | None, generation: str, *, cacheable: bool
) -> bytes | None:
    body = await _cached(feed, generation) if cacheable else None
    if body is None:
        body = await _built(session, feed, owner, now)
        if body is not None and cacheable:
            await _store(feed, body, generation)
    return body


async def _built(session: AsyncSession, feed: CalendarFeed, owner: User, now: datetime | None) -> bytes | None:
    """The feed's body built as its owner now; None for an agent whose person is gone or not active.

    A service account's feed reads for the person it works for, as every key of it does (rule 5 of the meetings
    read rule): it never shows what that person could not open, and nothing once that person is not active
    (its key gets 403 ``on_behalf_of_inactive`` then).
    """
    project_key = await _project_key(session, feed)
    # A calendar client polls, not the agent: a project its person no longer reaches is left out unaudited.
    with acting_principal.as_account(owner) as principal, project_reach.quietly():
        if principal is not None:
            try:
                await acting_principal.require_active_person(session, owner, principal)
            except acting_principal.OnBehalfOfError:
                return None
        return await build_feed(
            session,
            owner,
            _service.scope_of(feed, project_key),
            FeedOptions.from_stored(feed.options),
            name=feed.name,
            now=now,
        )


async def _project_key(session: AsyncSession, feed: CalendarFeed) -> str | None:
    if feed.project_id is None:
        return None
    return await session.scalar(select(Project.key).where(Project.id == feed.project_id))
