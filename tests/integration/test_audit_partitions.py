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
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.partitioning import ADVISORY_NAMESPACE
from specivo.tasks.partition_management import AUDIT_LOG, ensure_partitions, prune_partitions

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


async def test_a_new_month_gets_the_missing_issue_ids_index_and_trigger(session: AsyncSession) -> None:
    await ensure_partitions(session, today=date(2031, 11, 15))
    attached = await session.scalar(
        text(
            "SELECT EXISTS (SELECT 1 FROM pg_inherits i JOIN pg_index x ON x.indexrelid = i.inhrelid"
            " WHERE i.inhparent = 'ix_security_audit_issue_ids_missing'::regclass"
            " AND x.indrelid = 'security_audit_logs_2031_12'::regclass AND x.indisvalid)"
        )
    )
    assert attached
    await session.execute(
        text(
            "INSERT INTO security_audit_logs (event_type, details, created_at)"
            ' VALUES (\'sessions_revoked\', \'{"marker": "trigger-row", "issue_id": 1700000002}\', :at)'
        ),
        {"at": datetime(2031, 12, 3, tzinfo=UTC)},
    )
    assert await _home(session, "trigger-row") == "security_audit_logs_2031_12"
    stored = await session.scalar(
        text("SELECT issue_ids FROM security_audit_logs WHERE details->>'marker' = 'trigger-row'")
    )
    assert stored == [1700000002]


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


async def test_month_bounds_are_utc_midnight_whatever_the_session_time_zone(session: AsyncSession) -> None:
    await session.execute(text("SET LOCAL TimeZone = 'America/Los_Angeles'"))  # eight hours west of UTC
    # Before and after midnight UTC of March 1st; both are still February 28th in Los Angeles.
    await _insert(session, datetime(2034, 2, 28, 23, 30, tzinfo=UTC), "late-february")
    await _insert(session, datetime(2034, 3, 1, 0, 30, tzinfo=UTC), "early-march")

    created = await ensure_partitions(session, months_ahead=0, today=date(2034, 3, 1))

    assert created == ["security_audit_logs_2034_03"]
    assert await _home(session, "early-march") == "security_audit_logs_2034_03"
    assert await _home(session, "late-february") == "security_audit_logs_default"
    await session.execute(text("SET LOCAL TimeZone = 'UTC'"))
    bounds = await session.scalar(
        text("SELECT pg_get_expr(relpartbound, oid) FROM pg_class WHERE relname = 'security_audit_logs_2034_03'")
    )
    assert bounds == "FOR VALUES FROM ('2034-03-01 00:00:00+00') TO ('2034-04-01 00:00:00+00')"


async def test_a_new_month_meets_a_neighbour_created_with_local_time_bounds(session: AsyncSession) -> None:
    """Partitions made before the bounds were UTC keep theirs; the month next to one shares its edge."""
    await session.execute(
        text(
            "CREATE TABLE security_audit_logs_2034_06 PARTITION OF security_audit_logs"
            " FOR VALUES FROM ('2034-06-01 00:00+07') TO ('2034-07-01 00:00+07')"  # Asia/Bangkok midnight
        )
    )
    await _insert(session, datetime(2034, 5, 31, 17, 30, tzinfo=UTC), "bangkok-june")  # June 1st in Bangkok

    created = await ensure_partitions(session, months_ahead=2, today=date(2034, 5, 1))

    assert created == ["security_audit_logs_2034_05", "security_audit_logs_2034_07"]
    await session.execute(text("SET LOCAL TimeZone = 'UTC'"))
    bounds = {
        name: expr
        for name, expr in (
            await session.execute(
                text(
                    "SELECT relname, pg_get_expr(relpartbound, oid) FROM pg_class"
                    " WHERE relname IN ('security_audit_logs_2034_05', 'security_audit_logs_2034_07')"
                )
            )
        ).all()
    }
    assert bounds == {
        "security_audit_logs_2034_05": "FOR VALUES FROM ('2034-05-01 00:00:00+00') TO ('2034-05-31 17:00:00+00')",
        "security_audit_logs_2034_07": "FOR VALUES FROM ('2034-06-30 17:00:00+00') TO ('2034-08-01 00:00:00+00')",
    }
    assert await _home(session, "bangkok-june") == "security_audit_logs_2034_06"


def test_the_current_month_is_the_utc_one(monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo.tasks import partition_management

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            # 23:30 on April 30th in Los Angeles is already May in UTC.
            return datetime(2034, 5, 1, 6, 30, tzinfo=UTC).astimezone(tz) if tz else datetime(2034, 4, 30, 23, 30)

    monkeypatch.setattr(partition_management, "datetime", _Clock)
    assert partition_management._this_month() == date(2034, 5, 1)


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
    dropped = (await prune_partitions(db_engine, 12, today=date(1991, 11, 4))).names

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

    assert (await prune_partitions(db_engine, 0, today=date(2030, 11, 4))).names == []

    assert await _home(session, "kept-partition") == "security_audit_logs_2020_01"
    assert await _home(session, "kept-default") == "security_audit_logs_default"


async def test_prune_gives_up_on_a_busy_partition_and_drops_it_next_time(
    committed: AsyncSession, db_engine: AsyncEngine
) -> None:
    """A long read of the audit table makes the detach give up after its short lock wait; the next run drops it."""
    session = committed
    await ensure_partitions(session, months_ahead=1, today=date(1990, 9, 1))
    await session.commit()

    async with db_engine.connect() as reader:
        await reader.begin()
        # An open transaction that read the parent holds ACCESS SHARE on it until it ends.
        await reader.execute(text("SELECT count(*) FROM security_audit_logs WHERE created_at < '1990-10-01'"))
        busy = await prune_partitions(db_engine, 12, today=date(1991, 12, 4))
        assert busy.names == []
        assert {f.target for f in busy.failures} == {"security_audit_logs_1990_09", "security_audit_logs_1990_10"}
        assert all(f.sqlstate == "55P03" for f in busy.failures)  # lock_not_available
        await reader.rollback()

    assert await _is_partition(session, "security_audit_logs_1990_09")
    await session.rollback()
    assert set((await prune_partitions(db_engine, 12, today=date(1991, 12, 4))).names) == {
        "security_audit_logs_1990_09",
        "security_audit_logs_1990_10",
    }


async def test_prune_drops_a_monthly_table_left_detached(committed: AsyncSession, db_engine: AsyncEngine) -> None:
    """A month a past run detached but did not drop is no partition any more; retention drops it all the same."""
    session = committed
    await ensure_partitions(session, months_ahead=0, today=date(1990, 9, 1))
    await session.execute(text("ALTER TABLE security_audit_logs DETACH PARTITION security_audit_logs_1990_09"))
    # A table whose name only starts like a month's is no month: left alone.
    await session.execute(text("CREATE TABLE security_audit_logs_1990_09_copy (id int)"))
    await session.commit()

    dropped = (await prune_partitions(db_engine, 12, today=date(1991, 11, 4))).names

    assert dropped == ["security_audit_logs_1990_09"]
    assert not await _exists(session, "security_audit_logs_1990_09")
    # Not a month's name (fullmatch): kept.
    assert await _exists(session, "security_audit_logs_1990_09_copy")
    await session.execute(text("DROP TABLE security_audit_logs_1990_09_copy"))
    await session.commit()


async def test_prune_does_nothing_while_another_run_holds_the_partition_lock(
    committed: AsyncSession, db_engine: AsyncEngine
) -> None:
    session = committed
    await ensure_partitions(session, months_ahead=0, today=date(1990, 9, 1))
    await session.commit()

    async with db_engine.connect() as other:
        await other.begin()
        # What ensure_partitions holds while it works.
        await other.execute(
            text("SELECT pg_advisory_xact_lock(:namespace, hashtext(:key))"),
            {"namespace": ADVISORY_NAMESPACE, "key": AUDIT_LOG.key},
        )
        assert (await prune_partitions(db_engine, 12, today=date(1991, 11, 4))).skipped
        await other.rollback()

    assert await _is_partition(session, "security_audit_logs_1990_09")
    await session.rollback()
    assert (await prune_partitions(db_engine, 12, today=date(1991, 11, 4))).names == ["security_audit_logs_1990_09"]
