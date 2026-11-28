"""The agent activity ingest rate limit: per account, apart from usage batches (Redis-backed, so serial)."""

from __future__ import annotations

import os

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.services.api_key_service import ApiKeyService
from tests.factories.user import ServiceAccountFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6380/0")
URL = "/api/v1/agent-activity/ingest"
USAGE_URL = "/api/v1/ai-usage/ingest"


@pytest_asyncio.fixture(autouse=True)
async def clean_buckets(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
    monkeypatch.setattr(get_settings(), "ai_usage_ingest_rate_limit_per_minute", 2)
    r = aioredis.from_url(_REDIS_URL, decode_responses=True)

    async def _clear() -> None:
        for pattern in ("rl:agent_activity_ingest*", "rl:ai_usage_ingest*"):
            keys = await r.keys(pattern)
            if keys:
                await r.delete(*keys)

    await _clear()
    yield
    await _clear()
    await r.aclose()


async def test_activity_batches_are_limited_apart_from_usage_batches(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    user = ServiceAccountFactory.build(login="actrl-one", status="active")
    db_session.add(user)
    await db_session.flush()
    _key, raw = await ApiKeyService().create_key(db_session, user_id=user.id, name="rl", check_scope_access=False)
    await db_session.commit()
    headers = {"Authorization": f"Bearer {raw}"}

    statuses = [(await client.post(URL, content=b"{}", headers=headers)).status_code for _ in range(3)]
    assert statuses == [400, 400, 429]
    resp = await client.post(URL, content=b"{}", headers=headers)
    assert resp.json()["errors"][0]["code"] == "rate_limit_exceeded"
    assert int(resp.headers["Retry-After"]) >= 1

    # Usage batches have their own budget; reading the limits is not metered.
    assert (await client.post(USAGE_URL, content=b"{}", headers=headers)).status_code == 400
    info = (await client.get(URL, headers=headers)).json()
    assert info["rate_limit"] == {"requests": 2, "window_seconds": 60}
