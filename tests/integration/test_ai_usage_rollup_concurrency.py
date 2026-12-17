"""Concurrent ingests into the same rollup keys lose nothing and do not deadlock.

Real transactions on their own connections, committed for real (so marked
``serial``): one writer holds its transaction open after adding to a key while
another adds to the same key; then several writers add batches over the same
keys in different orders at once. The rollup must end with every entry
counted, and agree with the entries. Everything written is deleted at the end.
"""

from __future__ import annotations

import asyncio
import random
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.models.ai_usage_daily import AiUsageDaily
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.user import User
from specivo.services.ai_usage_rollup import rollup_drift
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_DAY = date(2026, 6, 1)


def _values(user_id: int, model: str, api: str = "1.00000001") -> dict[str, Any]:
    return {
        "user_id": user_id,
        "reporter_user_id": user_id,
        "source": "manual",
        "tool_slug": "claude-code",
        "provider": "testlab",
        "model": model,
        "usage_date": _DAY,
        "input": 100,
        "request_count": 1,
        "cost_type": "api",
        "priced_at": datetime(2026, 6, 1, tzinfo=UTC),
        "marginal_amount": Decimal(api),
        "marginal_currency": "USD",
        "api_equivalent_amount": Decimal(api),
        "api_equivalent_currency": "USD",
        "cost_basis": "calculated",
    }


async def _key_sums(engine: AsyncEngine, user_id: int) -> dict[str, tuple[int, Decimal | None]]:
    async with AsyncSession(engine) as s:
        rows = await s.execute(
            select(AiUsageDaily.model, AiUsageDaily.entries, AiUsageDaily.api_equivalent_amount).where(
                AiUsageDaily.user_id == user_id
            )
        )
        return {model: (int(n), amount) for model, n, amount in rows.all()}


async def test_concurrent_ingests_of_one_key_are_all_counted(db_engine: AsyncEngine) -> None:
    async with AsyncSession(db_engine) as s:
        user = UserFactory.build(login="rollup_conc_user", status="active")
        s.add(user)
        await s.flush()
        user_id = user.id
        await s.commit()
    try:
        held = asyncio.Event()

        async def first() -> None:
            async with db_engine.begin() as conn:
                await conn.execute(insert(AiUsageEntry).values([_values(user_id, "m-shared")]))
                held.set()
                # The second writer runs into this key while it is still uncommitted.
                await asyncio.sleep(0.5)

        async def second() -> None:
            await held.wait()
            async with db_engine.begin() as conn:
                await conn.execute(insert(AiUsageEntry).values([_values(user_id, "m-shared", "2")]))

        await asyncio.gather(first(), second())
        assert await _key_sums(db_engine, user_id) == {"m-shared": (2, Decimal("3.00000001"))}

        # Many writers at once, each a batch over the same keys in its own order.
        models = [f"m-{n}" for n in range(8)]

        async def writer(seed: int) -> None:
            rng = random.Random(seed)
            for _ in range(5):
                batch = [_values(user_id, rng.choice(models)) for _ in range(12)]
                async with db_engine.begin() as conn:
                    await conn.execute(insert(AiUsageEntry).values(batch))

        await asyncio.gather(*(writer(n) for n in range(8)))
        sums = await _key_sums(db_engine, user_id)
        assert sum(n for model, (n, _a) in sums.items() if model in models) == 8 * 5 * 12
        async with AsyncSession(db_engine) as s:
            count, sample = await rollup_drift(s)
            assert count == 0, sample
    finally:
        async with db_engine.begin() as conn:
            await conn.execute(delete(AiUsageEntry).where(AiUsageEntry.user_id == user_id))
            await conn.execute(delete(User).where(User.id == user_id))
        assert await _key_sums(db_engine, user_id) == {}
