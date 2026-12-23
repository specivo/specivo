"""The speech webhook receiver's rate limit per client address (Valkey-backed: serial)."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from specivo.core.config import get_settings

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

URL = "/api/v1/integrations/speech/webhook/"


async def test_requests_over_the_limit_are_429_before_any_check(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "speech_webhook_rate_limit_per_minute", 2)
    answers = [(await client.post(URL, content=b"{}")).status_code for _ in range(4)]
    # No connection: the first two are refused as not found, the rest by the limit.
    assert answers == [404, 404, 429, 429]
