"""The feed URL allows 60 requests an hour per feed (the 61st answers 429 with ``Retry-After``),
and 600 an hour per client address whatever the token, so made-up tokens cannot flood the store.

Serial: the limits live in the shared Redis.
"""

from __future__ import annotations

import secrets

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.rate_limit import RateLimiter
from specivo.services import calendar_feed_delivery
from specivo.services.calendar_feed_delivery import CLIENT_LIMIT_BUCKET, RATE_LIMIT_REQUESTS
from tests.integration.calendar_world import CalendarWorld, build_calendar_world, frozen_now  # noqa: F401
from tests.integration.feed_helpers import fetch, make_feed

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


@pytest.fixture
async def cw(db_session: AsyncSession, frozen_now) -> CalendarWorld:  # noqa: F811
    return await build_calendar_world(db_session, "ICR")


async def test_the_sixty_first_request_in_an_hour_is_429(
    client: AsyncClient, db_session: AsyncSession, cw: CalendarWorld
) -> None:
    _feed, token = await make_feed(db_session, cw.alex)
    for _ in range(RATE_LIMIT_REQUESTS):
        assert (await fetch(client, token)).status_code == 200
    refused = await fetch(client, token)
    assert refused.status_code == 429
    assert 0 < int(refused.headers["retry-after"]) <= 3600
    assert refused.headers["cache-control"] == "no-store"
    # Another token has its own bucket.
    _other, other_token = await make_feed(db_session, cw.alex, name="Other")
    assert (await fetch(client, other_token)).status_code == 200


async def test_one_client_is_limited_across_tokens_before_any_lookup(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(calendar_feed_delivery, "_client_limiter", RateLimiter(CLIENT_LIMIT_BUCKET, 3, 3600))
    answers = [(await fetch(client, secrets.token_urlsafe(32))).status_code for _ in range(4)]
    assert answers == [404, 404, 404, 429]


async def test_ipv6_addresses_of_one_64_share_one_client_bucket(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host rotating through its own IPv6 /64 gets no fresh bucket; another /64 does."""
    monkeypatch.setattr(calendar_feed_delivery, "_client_limiter", RateLimiter(CLIENT_LIMIT_BUCKET, 1, 3600))
    first = await calendar_feed_delivery.deliver(db_session, secrets.token_urlsafe(32), client="2001:db8:5:7::1")
    same_64 = await calendar_feed_delivery.deliver(db_session, secrets.token_urlsafe(32), client="2001:db8:5:7:ffff::9")
    other_64 = await calendar_feed_delivery.deliver(db_session, secrets.token_urlsafe(32), client="2001:db8:5:8::1")
    assert (first.status, same_64.status, other_64.status) == (404, 429, 404)
