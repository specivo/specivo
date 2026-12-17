"""Concurrent writers, the compactor and readers of the AI usage rollup neither wait for each other nor lose a write.

Real transactions on their own connections, committed for real (so marked
``serial``). Writers only append deltas, so two transactions writing the same
keys in opposite orders, or an ingest during an open cost recomputation, never
wait: every statement here runs under a short ``lock_timeout`` that a wait
would trip. The compactor folds what its snapshot sees: a delta committed
while it runs is either folded or left pending, never lost or counted twice.
Sums read through the rollup equal the entries' before and after every
compaction. Everything written is deleted at the end.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from specivo.models.ai_usage_daily import AiUsageDaily
from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.user import User
from specivo.services.ai_usage_rollup import (
    compact_rollup,
    grouped_sums,
    pending_deltas,
    rollup_drift,
    rollup_reads,
    usage_source,
)
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_DAY = date(2026, 6, 1)
#: Any wait for a lock fails the statement after this long (no test statement should wait at all).
_NO_WAIT = "1500ms"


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


@asynccontextmanager
async def _tx(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """A transaction in which any lock wait longer than :data:`_NO_WAIT` fails."""
    async with engine.begin() as conn:
        await conn.execute(text("SELECT set_config('lock_timeout', :v, true)"), {"v": _NO_WAIT})
        yield conn


async def _insert(conn: AsyncConnection, rows: list[dict[str, Any]]) -> list[int]:
    return list((await conn.execute(insert(AiUsageEntry).values(rows).returning(AiUsageEntry.id))).scalars())


async def _sums(engine: AsyncEngine, user_id: int, *, rollup: bool) -> list[dict[str, Any]]:
    """Per model, the user's sums read through the rollup (and its deltas) or from the entries."""
    conditions = [AiUsageEntry.user_id == user_id, AiUsageEntry.excluded_at.is_(None)]
    async with AsyncSession(engine) as s:
        with rollup_reads(rollup):
            assert usage_source(conditions, [AiUsageEntry.model]).rollup is rollup
            rows = await grouped_sums(s, conditions, {"model": AiUsageEntry.model})
    return sorted(rows, key=lambda r: r["model"])


async def _assert_exact(engine: AsyncEngine, user_id: int, when: str) -> list[dict[str, Any]]:
    live = await _sums(engine, user_id, rollup=True)
    assert live == await _sums(engine, user_id, rollup=False), when
    async with AsyncSession(engine) as s:
        count, sample = await rollup_drift(s)
    assert count == 0, (when, sample)
    return live


async def _compact(engine: AsyncEngine) -> Any:
    async with AsyncSession(engine) as s:
        done = await compact_rollup(s)
        await s.commit()
    return done


async def _pending(engine: AsyncEngine) -> int:
    async with AsyncSession(engine) as s:
        return await pending_deltas(s)


async def _rollup_alone(engine: AsyncEngine, user_id: int) -> dict[str, int]:
    async with AsyncSession(engine) as s:
        rows = await s.execute(select(AiUsageDaily.model, AiUsageDaily.entries).where(AiUsageDaily.user_id == user_id))
        return {model: int(n) for model, n in rows.all()}


@pytest_asyncio.fixture
async def user_id(db_engine: AsyncEngine) -> AsyncIterator[int]:
    async with AsyncSession(db_engine) as s:
        user = UserFactory.build(login="rollup_conc_user", status="active")
        s.add(user)
        await s.flush()
        uid = user.id
        await s.commit()
    try:
        yield uid
    finally:
        async with db_engine.begin() as conn:
            await conn.execute(delete(AiUsageEntry).where(AiUsageEntry.user_id == uid))
        await _compact(db_engine)
        assert await _rollup_alone(db_engine, uid) == {}
        async with db_engine.begin() as conn:
            await conn.execute(delete(User).where(User.id == uid))


async def test_opposite_key_orders_neither_deadlock_nor_wait(db_engine: AsyncEngine, user_id: int) -> None:
    """Two transactions update entries of the same four keys one statement at a time, in opposite orders."""
    models = [f"m-order-{n}" for n in range(4)]
    async with db_engine.begin() as conn:
        mine = await _insert(conn, [_values(user_id, m) for m in models])
        theirs = await _insert(conn, [_values(user_id, m) for m in models])
    await _compact(db_engine)  # the keys exist in the rollup, as on a live instance

    async with _tx(db_engine) as a, _tx(db_engine) as b:
        for step in range(4):
            await a.execute(update(AiUsageEntry).where(AiUsageEntry.id == mine[step]).values(input=500 + step))
            await b.execute(update(AiUsageEntry).where(AiUsageEntry.id == theirs[3 - step]).values(input=900 + step))
            # Each also reads the sums (the rollup and the pending deltas) mid-transaction.
            await a.execute(select(AiUsageDaily.id).where(AiUsageDaily.user_id == user_id))
    live = await _assert_exact(db_engine, user_id, "both committed")
    assert sum(r["tokens"]["input"] for r in live) == sum(500 + s for s in range(4)) + sum(900 + s for s in range(4))


async def test_an_ingest_during_an_open_recompute_does_not_wait(db_engine: AsyncEngine, user_id: int) -> None:
    async with db_engine.begin() as conn:
        await _insert(conn, [_values(user_id, "m-recompute") for _ in range(20)])
    await _compact(db_engine)
    async with _tx(db_engine) as recompute:
        # The recomputation's shape: lock the range's entries, then re-price them in one statement.
        await recompute.execute(select(AiUsageEntry.id).where(AiUsageEntry.user_id == user_id).with_for_update())
        await recompute.execute(
            update(AiUsageEntry)
            .where(AiUsageEntry.user_id == user_id)
            .values(api_equivalent_amount=AiUsageEntry.api_equivalent_amount * 2)
        )
        # Same day, model and user: the rollup key the recomputation just changed.
        async with _tx(db_engine) as ingest:
            await _insert(ingest, [_values(user_id, "m-recompute", "5")])
        # The compactor folds the committed ingest without waiting for the recomputation either.
        async with AsyncSession(db_engine) as s:
            await s.execute(text("SELECT set_config('lock_timeout', :v, true)"), {"v": _NO_WAIT})
            assert await compact_rollup(s) is not None
            await s.commit()
    live = await _assert_exact(db_engine, user_id, "recompute committed")
    assert live[0]["entries"] == 21
    assert live[0]["api"] == Decimal("1.00000001") * 2 * 20 + 5


async def test_totals_are_exact_before_and_after_compaction(db_engine: AsyncEngine, user_id: int) -> None:
    rng = random.Random(1217)
    async with db_engine.begin() as conn:
        ids = await _insert(conn, [_values(user_id, rng.choice(["m-a", "m-b", "m-c"])) for _ in range(30)])
    before = await _assert_exact(db_engine, user_id, "pending")
    assert await _pending(db_engine) > 0
    await _compact(db_engine)
    assert await _pending(db_engine) == 0
    assert await _assert_exact(db_engine, user_id, "compacted") == before
    # Negative deltas against compacted rows: deletions, exclusions and moves, then a key emptied entirely.
    async with db_engine.begin() as conn:
        await conn.execute(delete(AiUsageEntry).where(AiUsageEntry.id.in_(ids[:5])))
        await conn.execute(
            update(AiUsageEntry).where(AiUsageEntry.id.in_(ids[5:9])).values(excluded_at=datetime.now(UTC))
        )
        await conn.execute(update(AiUsageEntry).where(AiUsageEntry.id.in_(ids[9:12])).values(model="m-d"))
        await conn.execute(delete(AiUsageEntry).where(AiUsageEntry.user_id == user_id, AiUsageEntry.model == "m-c"))
    changed = await _assert_exact(db_engine, user_id, "changed, pending")
    assert "m-c" not in {r["model"] for r in changed}
    await _compact(db_engine)
    assert await _assert_exact(db_engine, user_id, "changed, compacted") == changed
    assert "m-c" not in await _rollup_alone(db_engine, user_id)


async def test_a_delta_committed_while_the_compactor_runs_is_kept(db_engine: AsyncEngine, user_id: int) -> None:
    """Folded or still pending, never lost or doubled; and only one compactor runs at a time."""
    async with db_engine.begin() as conn:
        await _insert(conn, [_values(user_id, "m-snap") for _ in range(3)])
    async with AsyncSession(db_engine) as compactor:
        assert await compact_rollup(compactor) is not None  # moved the 3, not committed yet
        # A second compactor finds the lock taken and does nothing.
        assert await _compact(db_engine) is None
        # A writer commits after the compaction's snapshot, without waiting for it.
        async with _tx(db_engine) as late:
            await _insert(late, [_values(user_id, "m-snap", "7")])
        # Readers see the folded deltas still pending until the compactor commits: no gap, no double count.
        assert (await _sums(db_engine, user_id, rollup=True))[0]["entries"] == 4
        await compactor.commit()
    assert await _pending(db_engine) >= 1  # the late delta waits for the next run
    live = await _assert_exact(db_engine, user_id, "late delta pending")
    assert live[0]["entries"] == 4
    await _compact(db_engine)
    assert await _rollup_alone(db_engine, user_id) == {"m-snap": 4}
    await _assert_exact(db_engine, user_id, "late delta folded")


async def test_writers_and_a_compactor_at_once_lose_nothing(db_engine: AsyncEngine, user_id: int) -> None:
    models = [f"m-{n}" for n in range(8)]
    done = asyncio.Event()

    async def writer(seed: int) -> None:
        rng = random.Random(seed)
        for _ in range(6):
            async with _tx(db_engine) as conn:
                ids = await _insert(conn, [_values(user_id, rng.choice(models)) for _ in range(10)])
                # Statements in this writer's own key order, against keys others write too.
                for entry_id in rng.sample(ids, 3):
                    await conn.execute(update(AiUsageEntry).where(AiUsageEntry.id == entry_id).values(input=7))
                await conn.execute(delete(AiUsageEntry).where(AiUsageEntry.id == ids[0]))

    async def compactor() -> int:
        runs = 0
        while not done.is_set():
            if await _compact(db_engine) is not None:
                runs += 1
            await asyncio.sleep(0.01)
        return runs

    running = asyncio.create_task(compactor())
    await asyncio.gather(*(writer(n) for n in range(8)))
    done.set()
    assert await running > 0
    live = await _assert_exact(db_engine, user_id, "writers done")
    assert sum(r["entries"] for r in live) == 8 * 6 * 9
    await _compact(db_engine)
    assert sum((await _rollup_alone(db_engine, user_id)).values()) == 8 * 6 * 9
    await _assert_exact(db_engine, user_id, "all folded")
