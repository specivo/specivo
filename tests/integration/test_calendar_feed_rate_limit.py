"""The feed URL allows 60 requests an hour per token: the 61st answers 429 with ``Retry-After``.

Serial: the limit lives in the shared Redis. An unknown token is limited the
same way (its bucket is the token's hash), so a 429 says nothing about
whether a feed exists.
"""

from __future__ import annotations

import secrets

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services.calendar_feed_delivery import RATE_LIMIT_REQUESTS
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


async def test_an_unknown_token_is_limited_like_a_known_one(client: AsyncClient) -> None:
    token = secrets.token_urlsafe(32)
    for _ in range(RATE_LIMIT_REQUESTS):
        assert (await fetch(client, token)).status_code == 404
    assert (await fetch(client, token)).status_code == 429
