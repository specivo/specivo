"""Two transactions that write overlapping settings in different orders queue instead of deadlocking.

Real transactions on connections of their own, each rolled back at the end, so
nothing is left behind. Without the settings write lock, the first pattern
below is a deadlock: each transaction holds one row the other one needs next.
A test in another xdist worker may hold the lock for its whole run, so every
wait has a generous limit and says so when it runs out.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Awaitable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.models.setting import Setting
from specivo.services.settings_service import SettingsService

#: Long enough for a waiting statement to be seen waiting, short enough to keep the test quick.
_WAIT = 0.3
#: A test in another worker may hold the settings write lock until it ends.
_LIMIT = 30
_HELD_ELSEWHERE = f"the settings write lock was held elsewhere for over {_LIMIT} s"


def _keys() -> tuple[str, str]:
    tag = uuid.uuid4().hex[:12]
    return f"test.lock_order.{tag}.a", f"test.lock_order.{tag}.b"


async def _within_limit(awaitable: Awaitable[Any]) -> Any:
    try:
        return await asyncio.wait_for(awaitable, timeout=_LIMIT)
    except TimeoutError:
        raise AssertionError(_HELD_ELSEWHERE) from None


@contextlib.asynccontextmanager
async def _two_sessions(engine: AsyncEngine) -> AsyncIterator[tuple[AsyncSession, AsyncSession, list[asyncio.Task]]]:
    """Two sessions on connections of their own; pending writes are cancelled and both are rolled back after."""
    tasks: list[asyncio.Task] = []
    async with engine.connect() as first_conn, engine.connect() as second_conn:
        first, second = AsyncSession(bind=first_conn), AsyncSession(bind=second_conn)
        try:
            yield first, second, tasks
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for session in (first, second):
                with contextlib.suppress(Exception):
                    await session.rollback()
                with contextlib.suppress(Exception):
                    await session.close()


async def test_writers_in_opposite_orders_queue_instead_of_deadlocking(db_engine: AsyncEngine) -> None:
    key_a, key_b = _keys()
    service = SettingsService()
    async with _two_sessions(db_engine) as (first, second, tasks):
        await _within_limit(service.set_many(first, {key_a: "1"}))

        # The second writer starts with the row the first one will want next.
        second_write = asyncio.create_task(service.set_many(second, {key_b: "2"}))
        tasks.append(second_write)
        await asyncio.sleep(_WAIT)
        assert not second_write.done(), "the second writer should wait for the first transaction"

        # The first transaction can still write that row: the second writer holds nothing yet.
        await _within_limit(service.set_many(first, {key_b: "1"}))
        await first.rollback()

        await _within_limit(second_write)
        await _within_limit(service.set_many(second, {key_a: "2"}))
        rows = await second.execute(select(Setting.key, Setting.value).where(Setting.key.in_((key_a, key_b))))
        assert dict(rows.all()) == {key_a: "2", key_b: "2"}


async def test_one_call_writes_its_keys_in_a_fixed_order(db_engine: AsyncEngine) -> None:
    key_a, key_b = _keys()
    service = SettingsService()
    async with _two_sessions(db_engine) as (first, second, tasks):
        first_write = asyncio.create_task(service.set_many(first, {key_b: "1", key_a: "1"}))
        second_write = asyncio.create_task(service.set_many(second, {key_a: "2", key_b: "2"}))
        tasks += [first_write, second_write]
        done, _pending = await asyncio.wait(
            {first_write, second_write}, timeout=_LIMIT, return_when=asyncio.FIRST_COMPLETED
        )
        assert done, _HELD_ELSEWHERE
        await asyncio.sleep(_WAIT)
        assert not (first_write.done() and second_write.done()), "the other writer waits for the first transaction"
        winner, loser = (first, second) if first_write in done else (second, first)
        await winner.rollback()
        await _within_limit(asyncio.gather(first_write, second_write))
        await loser.rollback()
