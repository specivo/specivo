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


async def test_a_delivery_waits_only_briefly_for_the_quota_lock(db_engine, monkeypatch: pytest.MonkeyPatch) -> None:
    """A burst of large messages must not tie up the pool: a delivery that cannot get the lock soon is temporary."""
    from sqlalchemy import text

    from specivo.core.lock_namespaces import LockNamespace
    from specivo.services.inbound_mail.sources import delivery
    from specivo.services.inbound_mail.sources.delivery import StorageBusyError

    monkeypatch.setattr(delivery, "QUOTA_LOCK_WAIT_MS", 200)
    holder = AsyncSession(db_engine, expire_on_commit=False)
    waiter = AsyncSession(db_engine, expire_on_commit=False)
    try:
        async with AsyncSession(db_engine) as setup:
            setup.add(Setting(key=ENABLED_KEY, value="true"))
            await setup.commit()
        await holder.execute(
            text("SELECT pg_advisory_xact_lock(:ns, 0)"), {"ns": int(LockNamespace.MAIL_IN_STORAGE_QUOTA)}
        )
        with pytest.raises(StorageBusyError) as busy:
            await deliver(waiter, build_message(message_id="<quota-busy@mail.example.com>"), source_id=None)
        assert busy.value.temporary
        await waiter.rollback()
        await holder.rollback()
        # Once the lock is free, the same message goes through.
        accepted = await deliver(waiter, build_message(message_id="<quota-busy@mail.example.com>"), source_id=None)
        assert not accepted.duplicate
    finally:
        await holder.rollback()
        await waiter.rollback()
        await holder.close()
        await waiter.close()
        async with AsyncSession(db_engine) as cleanup:
            await cleanup.execute(
                delete(InboundMessage).where(InboundMessage.message_id.like("%quota-%@mail.example.com%"))
            )
            await cleanup.execute(delete(Setting).where(Setting.key == ENABLED_KEY))
            await cleanup.commit()


async def test_the_quota_lock_puts_the_transactions_lock_timeout_back(db_engine) -> None:
    """The short wait is for the lock statement only: the transaction's own ``lock_timeout`` is back after it."""
    from sqlalchemy import text

    from specivo.services.inbound_mail.sources import delivery

    async with AsyncSession(db_engine) as session:
        await session.execute(text("SET LOCAL lock_timeout = '2s'"))
        await delivery._take_quota_lock(session)
        assert await session.scalar(text("SELECT current_setting('lock_timeout')")) == "2s"
        await session.rollback()


@pytest.fixture
async def pooled_engine():
    """An engine with a real pool, so a test can count the connections checked out."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from specivo.testing.conftest_base import TEST_DB_URL

    engine = create_async_engine(TEST_DB_URL, pool_size=2, max_overflow=0)
    try:
        yield engine
    finally:
        await engine.dispose()


async def test_a_delivery_waiting_for_a_slot_holds_no_connection(
    pooled_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services.inbound_mail.sources import delivery

    monkeypatch.setattr(get_settings(), "mail_in_delivery_concurrency", 1)
    session = AsyncSession(pooled_engine, expire_on_commit=False)
    try:
        async with AsyncSession(pooled_engine) as setup:
            setup.add(Setting(key=ENABLED_KEY, value="true"))
            await setup.commit()
        await session.scalar(select(func.count()).select_from(Setting))  # the caller left a transaction open
        slots = delivery.delivery_slots()
        await slots.acquire()  # another delivery holds the only slot
        try:
            waiting = asyncio.create_task(
                deliver(session, build_message(message_id="<quota-slot-1@mail.example.com>"), source_id=None)
            )
            await asyncio.sleep(0.3)
            assert not waiting.done()
            assert pooled_engine.pool.checkedout() == 0
        finally:
            slots.release()
        accepted = await asyncio.wait_for(waiting, timeout=30)
        assert not accepted.duplicate
    finally:
        await session.rollback()
        await session.close()
        async with AsyncSession(pooled_engine) as cleanup:
            await cleanup.execute(
                delete(InboundMessage).where(InboundMessage.message_id.like("%quota-%@mail.example.com%"))
            )
            await cleanup.execute(delete(Setting).where(Setting.key == ENABLED_KEY))
            await cleanup.commit()


async def test_a_delivery_with_no_free_slot_is_refused_as_temporary(db_engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo.services.inbound_mail.sources import delivery
    from specivo.services.inbound_mail.sources.delivery import StorageBusyError

    monkeypatch.setattr(get_settings(), "mail_in_delivery_concurrency", 1)
    monkeypatch.setattr(delivery, "QUOTA_LOCK_WAIT_MS", 200)
    slots = delivery.delivery_slots()
    await slots.acquire()
    try:
        async with AsyncSession(db_engine) as session:
            with pytest.raises(StorageBusyError) as busy:
                await deliver(session, build_message(message_id="<quota-slot-2@mail.example.com>"), source_id=None)
            assert busy.value.temporary
            assert (
                await session.scalar(
                    select(func.count()).where(InboundMessage.message_id == "<quota-slot-2@mail.example.com>")
                )
                == 0
            )
    finally:
        slots.release()
