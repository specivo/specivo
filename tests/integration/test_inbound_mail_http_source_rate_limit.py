"""The HTTP mail source's limits and throttled audit rows (Valkey-backed, so serial).

- Requests per client address: known and unknown sources share one bucket,
  checked before the token is looked up, so a leaked URL cannot be used to try
  secrets faster than the address budget.
- Messages per source per hour: over it the source answers 429 with
  ``Retry-After`` and stores nothing.
- Refusals without a known source are audited at most once a minute per
  address and reason.
"""

from __future__ import annotations

import os

import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.inbound_mail import InboundMessage
from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.inbound_mail import build_message, enable_mail_in
from tests.fixtures.inbound_mail_http import http_source, post_mail

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.usefixtures("mail_in_storage"),
]

_REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6380/0")
_PATTERNS = ("rl:mail_in_http*", "rl:mail_in_source*", "audit:throttle:mail_in_source_rejected:*")


@pytest_asyncio.fixture(autouse=True)
async def clean_buckets(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
    r = aioredis.from_url(_REDIS_URL, decode_responses=True)

    async def _clear() -> None:
        for pattern in _PATTERNS:
            keys = await r.keys(pattern)
            if keys:
                await r.delete(*keys)

    await _clear()
    yield
    await _clear()
    await r.aclose()


def _mail(n: int) -> bytes:
    return build_message(message_id=f"<rate-{n}@mail.example.com>")


async def _stored(db: AsyncSession) -> int:
    return len(list((await db.execute(select(InboundMessage.id))).scalars().all()))


async def test_requests_are_limited_per_address(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_http_rate_limit_per_minute", 3)
    await enable_mail_in(db_session)
    minted = await http_source(db_session)

    unknown = await post_mail(client, "u" * 43, _mail(1), "x")
    forged = await post_mail(client, minted.token, _mail(2), "wrong")
    real = await post_mail(client, minted.token, _mail(3), minted.secret)
    over = await post_mail(client, minted.token, _mail(4), minted.secret)

    assert [r.status_code for r in (unknown, forged, real, over)] == [404, 401, 202, 429]
    assert "Retry-After" in over.headers
    assert await _stored(db_session) == 1


async def test_a_source_is_limited_per_hour(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_source_messages_per_hour", 2)
    await enable_mail_in(db_session)
    minted = await http_source(db_session)
    other = await http_source(db_session, "Other")

    answers = [await post_mail(client, minted.token, _mail(i), minted.secret) for i in range(3)]
    elsewhere = await post_mail(client, other.token, _mail(9), other.secret)

    assert [a.status_code for a in answers] == [202, 202, 429]
    assert int(answers[2].headers["Retry-After"]) > 0
    assert elsewhere.status_code == 202
    assert await _stored(db_session) == 3


async def test_unknown_sources_and_mail_off_are_audited_once_a_minute(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await enable_mail_in(db_session)
    minted = await http_source(db_session)
    for n in range(3):
        assert (await post_mail(client, "u" * 43, _mail(n), minted.secret)).status_code == 404
    await enable_mail_in(db_session, enabled=False)
    for n in range(2):
        assert (await post_mail(client, minted.token, _mail(n), minted.secret)).status_code == 404

    stmt = select(SecurityAuditLog).where(SecurityAuditLog.event_type == "mail_in_source_rejected")
    rows = list((await db_session.execute(stmt)).scalars().all())
    assert sorted(r.details["reason"] for r in rows) == ["disabled", "unknown_source"]
    assert all(minted.token not in str(r.details) and minted.secret not in str(r.details) for r in rows)
