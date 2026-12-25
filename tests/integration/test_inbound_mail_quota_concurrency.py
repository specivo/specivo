"""Parallel deliveries never store more than the storage quota together.

Each delivery checks the raw bytes kept against ``MAIL_IN_STORAGE_QUOTA_MB``
and then stores its own: without serialising the two, deliveries that run at
once all see the same total and all pass. Needs committed rows that several
connections see, so it commits for real and cleans up after itself;
``serial`` because it turns the instance switch ``mail_in.enabled`` on.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.inbound_mail import InboundMessage
from specivo.models.setting import Setting
from specivo.services.inbound_mail.settings import ENABLED_KEY
from specivo.services.inbound_mail.sources.delivery import StorageFullError, deliver
from specivo.testing.inbound_mail import build_message

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.usefixtures("mail_in_storage"),
]

_PARALLEL = 6
_MB = 1024 * 1024


async def test_parallel_deliveries_stay_within_the_quota(db_engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "mail_in_storage_quota_mb", 1)
    # Each message is a little under a third of the quota: three fit, six do not.
    body = "q" * (330 * 1024)
    messages = [build_message(message_id=f"<quota-{n}@mail.example.com>", body=body) for n in range(_PARALLEL)]
    sessions = [AsyncSession(db_engine, expire_on_commit=False) for _ in range(_PARALLEL)]
    try:
        async with AsyncSession(db_engine) as setup:
            setup.add(Setting(key=ENABLED_KEY, value="true"))
            await setup.commit()

        async def one(session: AsyncSession, raw: bytes) -> bool:
            try:
                await deliver(session, raw, source_id=None)
            except StorageFullError:
                await session.rollback()
                return False
            return True

        results = await asyncio.gather(*(one(s, m) for s, m in zip(sessions, messages, strict=True)))

        async with AsyncSession(db_engine) as check:
            stored = await check.scalar(
                select(func.coalesce(func.sum(InboundMessage.raw_size), 0)).where(InboundMessage.raw_path.is_not(None))
            )
        assert int(stored or 0) <= _MB
        assert results.count(True) == 3
        async with AsyncSession(db_engine) as check:
            mine = await check.scalar(
                select(func.count()).where(InboundMessage.message_id.like("%quota-%@mail.example.com%"))
            )
        assert mine == 3  # the clean-up below finds every row this test stored
    finally:
        for session in sessions:
            await session.rollback()
            await session.close()
        async with AsyncSession(db_engine) as cleanup:
            await cleanup.execute(
                delete(InboundMessage).where(InboundMessage.message_id.like("%quota-%@mail.example.com%"))
            )
            await cleanup.execute(delete(Setting).where(Setting.key == ENABLED_KEY))
            await cleanup.commit()
