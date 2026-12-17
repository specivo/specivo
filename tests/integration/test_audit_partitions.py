"""Audit log partitions against PostgreSQL: created ahead, rows moved out of the default, pruned.

Serial: the partition DDL locks the shared ``security_audit_logs`` parent.
Each test runs in a transaction of its own that is rolled back, so the tables
it creates or drops come back as they were. The usual ``db_session`` is not
used: the engine fixture's teardown deletes audit rows from another
connection when a test wrote any, which would wait on this transaction's locks.

Months far from today are used so no real partition is in the way. The
retention tests commit (retention runs in autocommit on connections of its
own) and drop what they made afterwards.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, date, datetime

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.tasks import partition_management
from specivo.tasks.partition_management import ensure_partitions, prune_partitions

pytestmark = [pytest.mark.integration, pytest.mark.serial]


@pytest_asyncio.fixture
async def session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    async with db_engine.connect() as conn:
        transaction = await conn.begin()
        try:
            yield AsyncSession(bind=conn, expire_on_commit=False)
        finally:
            await transaction.rollback()


async def _insert(session: AsyncSession, at: datetime, marker: str) -> None:
    await session.execute(
        text("INSERT INTO security_audit_logs (event_type, details, created_at) VALUES ('sessions_revoked', :d, :at)"),
        {"d": f'{{"marker": "{marker}"}}', "at": at},
    )


async def _home(session: AsyncSession, marker: str) -> str | None:
    """The partition holding the row with *marker*."""
    return await session.scalar(
        text("SELECT tableoid::regclass::text FROM security_audit_logs WHERE details->>'marker' = :m"), {"m": marker}
    )


async def _exists(session: AsyncSession, name: str) -> bool:
    return bool(await session.scalar(text("SELECT to_regclass(:n) IS NOT NULL"), {"n": name}))


async def _is_partition(session: AsyncSession, name: str) -> bool:
    return bool(
        await session.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_inherits WHERE inhrelid = to_regclass(:n) "
                "AND inhparent = 'security_audit_logs'::regclass)"
            ),
            {"n": name},
        )
    )


async def test_ensure_partitions_creates_the_current_month_and_the_next_three(session: AsyncSession) -> None:
    created = await ensure_partitions(session, today=date(2031, 11, 15))

    assert created == [f"security_audit_logs_{m}" for m in ("2031_11", "2031_12", "2032_01", "2032_02")]
    assert all([await _is_partition(session, name) for name in created])
    assert await ensure_partitions(session, today=date(2031, 11, 15)) == []


async def test_ensure_partitions_moves_rows_out_of_the_default_partition(session: AsyncSession) -> None:
    await _insert(session, datetime(2031, 5, 15, 12, tzinfo=UTC), "early-row")
    await _insert(session, datetime(2031, 9, 2, tzinfo=UTC), "later-row")
    assert await _home(session, "early-row") == "security_audit_logs_default"

    created = await ensure_partitions(session, months_ahead=0, today=date(2031, 5, 10))

    assert created == ["security_audit_logs_2031_05"]
    assert await _is_partition(session, "security_audit_logs_2031_05")
    assert await _home(session, "early-row") == "security_audit_logs_2031_05"
    assert await _home(session, "later-row") == "security_audit_logs_default"
    # The moved table carries the parent's indexes, primary key included, once attached.
    indexes = await session.scalar(
        text("SELECT count(*) FROM pg_indexes WHERE tablename = 'security_audit_logs_2031_05'")
    )
    parent_indexes = await session.scalar(
        text("SELECT count(*) FROM pg_indexes WHERE tablename = 'security_audit_logs'")
    )
    assert indexes == parent_indexes
    # New rows for the month land in it.
    await _insert(session, datetime(2031, 5, 20, tzinfo=UTC), "new-row")
    assert await _home(session, "new-row") == "security_audit_logs_2031_05"


async def test_ensure_partitions_one_failed_month_does_not_stop_the_rest(session: AsyncSession) -> None:
    # A table already covering part of June makes June's partition fail (overlap).
    await session.execute(
        text(
            "CREATE TABLE security_audit_logs_overlap PARTITION OF security_audit_logs "
            "FOR VALUES FROM ('2031-06-10') TO ('2031-06-20')"
        )
    )

    created = await ensure_partitions(session, months_ahead=2, today=date(2031, 5, 1))

    assert created == ["security_audit_logs_2031_05", "security_audit_logs_2031_07"]
    assert not await _exists(session, "security_audit_logs_2031_06")


# Retention runs in autocommit on connections of its own, so its tests commit and clean up after themselves.


@pytest_asyncio.fixture
async def committed(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session whose work is committed; every partition and row of the far years used here goes afterwards."""
    async with AsyncSession(bind=db_engine, expire_on_commit=False) as s:
        try:
            yield s
        finally:
            await s.rollback()
            for name in (
                await s.scalars(
                    text(
                        "SELECT relname FROM pg_class WHERE relkind = 'r' "
                        "AND relname ~ '^security_audit_logs_(1990|2019|2020)_'"
                    )
                )
            ).all():
                await s.execute(text(f"DROP TABLE IF EXISTS {name}"))
            await s.execute(text("DELETE FROM security_audit_logs_default WHERE details ? 'marker'"))
            await s.commit()


async def test_prune_drops_old_partitions_only(committed: AsyncSession, db_engine: AsyncEngine) -> None:
    session = committed
    await ensure_partitions(session, months_ahead=2, today=date(1990, 9, 1))
    await _insert(session, datetime(1990, 9, 5, tzinfo=UTC), "in-september")
    await _insert(session, datetime(1990, 6, 15, tzinfo=UTC), "old-default")
    await _insert(session, datetime(1990, 12, 15, tzinfo=UTC), "recent-default")
    await session.commit()

    # Cutoff: 1990-11-01, twelve months before November 1991. Far in the past, so no real partition goes.
    dropped = await prune_partitions(db_engine, 12, today=date(1991, 11, 4))

    assert {"security_audit_logs_1990_09", "security_audit_logs_1990_10"} <= set(dropped)
    assert "security_audit_logs_1990_11" not in dropped
    assert all(name < "security_audit_logs_1990_11" for name in dropped)
    assert not await _exists(session, "security_audit_logs_1990_09")
    assert await _is_partition(session, "security_audit_logs_1990_11")
    assert await _exists(session, "security_audit_logs_default")
    assert await _home(session, "in-september") is None
    assert await _home(session, "old-default") is None
    assert await _home(session, "recent-default") == "security_audit_logs_default"


async def test_prune_zero_months_keeps_everything(committed: AsyncSession, db_engine: AsyncEngine) -> None:
    session = committed
    await ensure_partitions(session, months_ahead=0, today=date(2020, 1, 1))
    await _insert(session, datetime(2020, 1, 5, tzinfo=UTC), "kept-partition")
    await _insert(session, datetime(2019, 6, 5, tzinfo=UTC), "kept-default")
    await session.commit()

    assert await prune_partitions(db_engine, 0, today=date(2030, 11, 4)) == []

    assert await _home(session, "kept-partition") == "security_audit_logs_2020_01"
    assert await _home(session, "kept-default") == "security_audit_logs_default"


async def test_prune_gives_up_on_a_busy_partition_without_holding_writes(
    committed: AsyncSession, db_engine: AsyncEngine
) -> None:
    """A long read of the audit table makes the detach give up after the short lock wait; writes are not held."""
    session = committed
    await ensure_partitions(session, months_ahead=1, today=date(1990, 9, 1))
    await session.commit()

    async with db_engine.connect() as reader:
        await reader.begin()
        # An open transaction that read the parent holds ACCESS SHARE on it until it ends.
        await reader.execute(text("SELECT count(*) FROM security_audit_logs WHERE created_at < '1990-10-01'"))
        dropped = await prune_partitions(db_engine, 12, today=date(1991, 12, 4))
        assert dropped == []
        # A write in the meantime is not queued behind a waiting detach (the detach gave up).
        async with db_engine.connect() as writer:
            await writer.execute(text("SET lock_timeout = '2s'"))
            await writer.execute(
                text("INSERT INTO security_audit_logs (event_type, details) VALUES ('sessions_revoked', :d)"),
                {"d": '{"marker": "while-busy"}'},
            )
            await writer.rollback()
        await reader.rollback()

    assert await _is_partition(session, "security_audit_logs_1990_09")
    # The next run, with nobody reading, drops them.
    assert set(await prune_partitions(db_engine, 12, today=date(1991, 12, 4))) == {
        "security_audit_logs_1990_09",
        "security_audit_logs_1990_10",
    }


@pytest_asyncio.fixture
async def without_default(committed: AsyncSession, db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """The audit table without its default partition (detached for the test, attached again after)."""
    async with db_engine.begin() as conn:
        await conn.execute(text("ALTER TABLE security_audit_logs DETACH PARTITION security_audit_logs_default"))
    try:
        yield committed
    finally:
        async with db_engine.begin() as conn:
            await conn.execute(
                text("ALTER TABLE security_audit_logs ATTACH PARTITION security_audit_logs_default DEFAULT")
            )


async def _pending(session: AsyncSession, name: str) -> bool:
    return bool(
        await session.scalar(
            text("SELECT inhdetachpending FROM pg_inherits WHERE inhrelid = to_regclass(:n)"), {"n": name}
        )
    )


async def test_prune_detaches_concurrently_without_a_default_partition(
    without_default: AsyncSession, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a default partition the detach is concurrent: interrupted by a reader that stays longer than
    it waits, it leaves the partition pending detach, and the next run finishes it."""
    monkeypatch.setattr(partition_management, "CONCURRENT_DETACH_LOCK_TIMEOUT", "300ms")
    session = without_default
    await ensure_partitions(session, months_ahead=1, today=date(1990, 9, 1))
    await session.commit()

    async with db_engine.connect() as reader:
        await reader.begin()
        await reader.execute(text("SELECT count(*) FROM security_audit_logs WHERE created_at < '1990-10-01'"))
        # The concurrent detach waits for the reader past its lock wait and is cancelled half-way.
        dropped = await prune_partitions(db_engine, 12, today=date(1991, 12, 4))
        assert dropped == []
        assert await _pending(session, "security_audit_logs_1990_09")
        await reader.rollback()
    # A concurrent detach waits for every older transaction: end this session's read.
    await session.rollback()

    # The next run finishes the interrupted detach (FINALIZE) and detaches the other month concurrently.
    assert set(await prune_partitions(db_engine, 12, today=date(1991, 12, 4))) == {
        "security_audit_logs_1990_09",
        "security_audit_logs_1990_10",
    }
    assert not await _exists(session, "security_audit_logs_1990_09")
    assert not await _exists(session, "security_audit_logs_1990_10")


async def test_prune_finishes_a_detach_left_pending(without_default: AsyncSession, db_engine: AsyncEngine) -> None:
    session = without_default
    await ensure_partitions(session, months_ahead=0, today=date(1990, 9, 1))
    await session.commit()
    # Interrupt a concurrent detach after its first transaction: a reader holds the parent, the detach times out.
    async with db_engine.connect() as reader:
        await reader.begin()
        await reader.execute(text("SELECT count(*) FROM security_audit_logs WHERE created_at < '1990-10-01'"))
        async with db_engine.connect() as raw:
            conn = await raw.execution_options(isolation_level="AUTOCOMMIT")
            await conn.execute(text("SET statement_timeout = '300ms'"))
            with pytest.raises(DBAPIError):
                await conn.execute(
                    text("ALTER TABLE security_audit_logs DETACH PARTITION security_audit_logs_1990_09 CONCURRENTLY")
                )
        await reader.rollback()
    assert await _pending(session, "security_audit_logs_1990_09")
    await session.rollback()

    assert await prune_partitions(db_engine, 12, today=date(1991, 11, 4)) == ["security_audit_logs_1990_09"]
    assert not await _exists(session, "security_audit_logs_1990_09")
