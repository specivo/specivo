"""How a month partition of the passage tables is attached next to a default partition, against PostgreSQL.

``specivo.core.partitioning`` proves the month absent from each default with a
valid ``CHECK (NOT (the month))``, so the attach skips its own scan of the
default. A month that has not begun gets the constraint ``NOT VALID`` in a
step of its own and validates it in the next (a scan that blocks no reader
or writer). A month that has begun, or has rows waiting in a default, is
attached in one step with its writers waiting: the rows go through a
holding table, a write of the month meanwhile waits and then succeeds.
These tests read PostgreSQL's own word for the skipped scan (its DEBUG1
notice), and look at the locks from a second connection.

Serial: the DDL locks the shared passage tables. Most tests run in a
transaction that is rolled back; the lock tests need each step committed
(the daily task's mode), so they commit and drop the ``chat`` partitions they
made afterwards (a fresh database has none).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.conversations.ids import uuid7_at
from specivo.core import partitioning
from tests.integration.test_conversation_partitions import (
    OLD,
    TABLES,
    TODAY,
    _chat_group,
    _conversation,
    _history,
    _home,
    _homes,
    _passage,
    ensure_conversation_partitions,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

DEFAULTS = [f"{table}_chat_default" for table in TABLES]
IMPLIED = "is implied by existing constraints"
MAY_TO_AUGUST = [date(2031, m, 1) for m in (5, 6, 7, 8)]


async def _ensure_chat(session: AsyncSession, months: list[date]) -> list[str]:
    """The ``chat`` group alone, each step committed (the daily task's mode): no other kind's tables change."""
    return await partitioning.ensure(session, _chat_group(), months, commit=True)


async def drop_chat_partitions(session: AsyncSession) -> None:
    """Leave the passage tables as a fresh database has them: without partitions for ``chat``."""
    for table in reversed(TABLES):  # the tables that point at others first
        if await partitioning.exists(session, f"conv.{table}_chat"):
            # Detached first: a referenced partition cannot be dropped while it is attached.
            await session.execute(text(f"ALTER TABLE conv.{table} DETACH PARTITION conv.{table}_chat"))
    for table in reversed(TABLES):
        await session.execute(text(f"DROP TABLE IF EXISTS conv.{table}_chat"))


@pytest_asyncio.fixture
async def session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    async with db_engine.connect() as conn:
        transaction = await conn.begin()
        try:
            yield AsyncSession(bind=conn, expire_on_commit=False)
        finally:
            await transaction.rollback()


@pytest_asyncio.fixture
async def committed(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session whose work is committed; the ``chat`` partitions and conversations go afterwards."""
    async with AsyncSession(bind=db_engine, expire_on_commit=False) as s:
        try:
            yield s
        finally:
            await s.rollback()
            await drop_chat_partitions(s)
            await s.execute(text("DELETE FROM conv.conversations WHERE kind = 'chat' AND project_id = 987654"))
            await s.commit()


async def _notices(session: AsyncSession) -> list[str]:
    """The server's messages to this session from now on, DEBUG1 included."""
    raw = await (await session.connection()).get_raw_connection()
    messages: list[str] = []
    raw.driver_connection.add_log_listener(lambda _conn, message: messages.append(message.message))
    await session.execute(text("SET LOCAL client_min_messages = debug1"))
    return messages


async def _constraints(session: AsyncSession) -> list[str]:
    rows = await session.scalars(
        text(
            "SELECT conname FROM pg_constraint WHERE starts_with(conname, 'ck_attach_')"
            " AND conrelid::regclass::text LIKE 'conv.%chat_default'"
        )
    )
    return list(rows.all())


def _implied(messages: list[str]) -> set[str]:
    """The defaults PostgreSQL did not scan at an attach: their constraint proved the month absent."""
    return {name for name in DEFAULTS for m in messages if IMPLIED in m and f'"{name}"' in m}


async def test_an_attach_proves_the_month_absent_from_the_default_instead_of_scanning_it(
    session: AsyncSession,
) -> None:
    await _conversation(session)
    await ensure_conversation_partitions(session, today=TODAY)
    messages = await _notices(session)

    created = await ensure_conversation_partitions(session, months_ahead=4, today=TODAY)

    assert created["chat"] == [f"conv.{table}_chat_2031_09" for table in TABLES]
    assert _implied(messages) == set(DEFAULTS)
    assert await _constraints(session) == []  # dropped once attached


async def test_rows_waiting_in_the_default_go_through_a_holding_table_unchanged(session: AsyncSession) -> None:
    chat = await _conversation(session)
    await ensure_conversation_partitions(session, today=TODAY)
    passage = await _passage(session, chat, OLD)
    history = await _history(session, chat, OLD)
    seq = await session.scalar(
        text("SELECT seq FROM conv.passage_revisions WHERE id = :id"), {"id": history["revision"]}
    )
    messages = await _notices(session)

    created = await ensure_conversation_partitions(session, today=TODAY)

    assert created["chat"] == [f"conv.{table}_chat_2026_05" for table in TABLES]
    assert _implied(messages) == set(DEFAULTS)
    assert await _home(session, "passages", "id", passage) == "conv.passages_chat_2026_05"
    assert set((await _homes(session, history)).values()) == {f"conv.{table}_chat_2026_05" for table in TABLES[1:4]}
    # The identity column kept its value (the rows went back with OVERRIDING SYSTEM VALUE), the links held.
    assert (
        await session.scalar(text("SELECT seq FROM conv.passage_revisions WHERE id = :id"), {"id": history["revision"]})
        == seq
    )
    assert (
        await session.scalar(
            text("SELECT redaction_id FROM conv.passage_revision_originals WHERE revision_id = :id"),
            {"id": history["revision"]},
        )
        == history["redaction"]
    )
    held = await session.scalar(text("SELECT count(*) FROM pg_class WHERE relname LIKE '\\_partition\\_hold\\_%'"))
    assert held == 0
    assert await _constraints(session) == []


async def test_constraints_left_by_a_run_that_stopped_are_dropped_by_the_next(session: AsyncSession) -> None:
    await _conversation(session)
    await ensure_conversation_partitions(session, today=TODAY)
    await session.execute(
        text(
            "ALTER TABLE conv.passages_chat_default ADD CONSTRAINT ck_attach_2031_12"
            " CHECK (NOT (id >= '00000000-0000-7000-8000-000000000000')) NOT VALID"
        )
    )

    await ensure_conversation_partitions(session, today=TODAY)

    assert await _constraints(session) == []


async def test_a_failed_attach_drops_its_constraints_and_writes_go_on(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = await _conversation(session)
    await ensure_conversation_partitions(session, today=TODAY)

    async def broken(*_args: Any) -> dict[str, int]:
        raise RuntimeError("attach failed")

    monkeypatch.setattr(partitioning, "_attach_checked", broken)
    created = await ensure_conversation_partitions(session, months_ahead=4, today=TODAY)

    assert created == {}
    assert await _constraints(session) == []
    # A row of the month that was not attached still has a home: the default.
    september = await _passage(session, chat, datetime(2031, 9, 3, tzinfo=UTC))
    assert await _home(session, "passages", "id", september) == "conv.passages_chat_default"


async def _locks_of(other: AsyncSession, pid: int, table: str) -> set[str]:
    rows = await other.scalars(
        text("SELECT mode FROM pg_locks WHERE pid = :pid AND relation = to_regclass(:t) AND granted"),
        {"pid": pid, "t": table},
    )
    return set(rows.all())


async def test_while_the_default_is_scanned_readers_and_other_months_writers_go_on(
    committed: AsyncSession, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = await _conversation(committed)
    await committed.commit()
    await _ensure_chat(committed, MAY_TO_AUGUST)
    seen: list[dict[str, Any]] = []
    validate = partitioning._validate

    async def watched(session: AsyncSession, plan: Any) -> None:
        await validate(session, plan)  # the scan; its lock is held until the step commits
        pid = int(await session.scalar(text("SELECT pg_backend_pid()")) or 0)
        async with db_engine.connect() as conn:
            other = AsyncSession(bind=conn)
            await other.execute(text("SET lock_timeout = '500ms'"))
            modes = await _locks_of(other, pid, "conv.passages_chat_default")
            read = await other.scalar(text("SELECT count(*) FROM conv.passages_chat_default"))
            # A row of another month still enters the default meanwhile (rolled back with this connection).
            await _passage(other, chat, datetime(2028, 2, 2, tzinfo=UTC))
            seen.append({"modes": modes, "read": read})

    monkeypatch.setattr(partitioning, "_validate", watched)
    created = await _ensure_chat(committed, [date(2031, 9, 1)])

    assert created == [f"conv.{t}_chat_2031_09" for t in TABLES]
    assert seen
    for step in seen:
        assert "ShareUpdateExclusiveLock" in step["modes"]  # VALIDATE CONSTRAINT
        assert "AccessExclusiveLock" not in step["modes"]
        assert step["read"] == 0


async def test_while_waiting_rows_are_held_readers_go_on_and_nothing_takes_the_exclusive_lock_early(
    committed: AsyncSession, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = await _conversation(committed)
    await committed.commit()
    await _ensure_chat(committed, MAY_TO_AUGUST)
    passage = await _passage(committed, chat, OLD)
    await committed.commit()
    seen: list[dict[str, Any]] = []
    hold = partitioning._hold

    async def watched(session: AsyncSession, *args: Any) -> Any:
        held = await hold(session, *args)
        pid = int(await session.scalar(text("SELECT pg_backend_pid()")) or 0)
        async with db_engine.connect() as conn:
            other = AsyncSession(bind=conn)
            await other.execute(text("SET lock_timeout = '500ms'"))
            seen.append(
                {
                    "modes": await _locks_of(other, pid, "conv.passages_chat_default"),
                    "parent": await _locks_of(other, pid, "conv.passages_chat"),
                    # The rows sit in the holding table until the step commits: readers see them in the default.
                    "read": await other.scalar(
                        text("SELECT count(*) FROM conv.passages_chat_default WHERE id = :id"), {"id": passage}
                    ),
                }
            )
        return held

    monkeypatch.setattr(partitioning, "_hold", watched)
    created = await _ensure_chat(committed, MAY_TO_AUGUST)

    assert created == [f"conv.{table}_chat_2026_05" for table in TABLES]
    assert seen
    assert "AccessExclusiveLock" not in seen[0]["modes"]
    assert "ExclusiveLock" in seen[0]["modes"]  # writers of the default wait for the step, readers do not
    assert "ExclusiveLock" in seen[0]["parent"]  # and writers of the kind wait before they route a row
    assert seen[0]["read"] == 1
    assert await _home(committed, "passages", "id", passage) == "conv.passages_chat_2026_05"
    assert await _constraints(committed) == []


async def test_a_write_of_a_waiting_month_during_the_attach_waits_and_succeeds(
    committed: AsyncSession, db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = await _conversation(committed)
    await committed.commit()
    await _ensure_chat(committed, MAY_TO_AUGUST)
    waiting = await _passage(committed, chat, OLD)
    await committed.commit()
    late = uuid7_at(OLD + timedelta(hours=1))
    writer: list[asyncio.Task[None]] = []

    async def write() -> None:
        async with db_engine.connect() as conn:
            await conn.execute(text("SET lock_timeout = '20s'"))
            await conn.execute(
                text(
                    "INSERT INTO conv.passages (kind, id, conversation_id, project_id, number, position, occurred_at,"
                    " text_origin, text, lock_version)"
                    " VALUES ('chat', :id, :c, 987654, 2, 2, :at, 'typed', 'Written meanwhile', 1)"
                ),
                {"id": late, "c": chat, "at": OLD + timedelta(hours=1)},
            )
            await conn.commit()

    hold = partitioning._hold

    async def held_then_written(session: AsyncSession, *args: Any) -> Any:
        held = await hold(session, *args)
        writer.append(asyncio.create_task(write()))
        async with db_engine.connect() as conn:  # wait until the write waits for this step's lock
            for _ in range(200):
                if await conn.scalar(
                    text(
                        "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a USING (pid)"
                        " WHERE NOT l.granted AND a.query LIKE 'INSERT INTO conv.passages%'"
                    )
                ):
                    break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("the write did not wait for the attach")
        assert not writer[0].done()
        return held

    monkeypatch.setattr(partitioning, "_hold", held_then_written)
    created = await _ensure_chat(committed, MAY_TO_AUGUST)
    await asyncio.wait_for(writer[0], timeout=30)  # raises if the write failed

    assert created == [f"conv.{table}_chat_2026_05" for table in TABLES]
    assert await _home(committed, "passages", "id", waiting) == "conv.passages_chat_2026_05"
    assert await _home(committed, "passages", "id", late) == "conv.passages_chat_2026_05"
    assert await _constraints(committed) == []


async def test_a_month_that_has_begun_is_never_left_with_a_constraint_between_steps(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The current month is attached in one step: a stop after it leaves no constraint that refuses its writes."""
    await _conversation(session)
    added: list[Any] = []
    add = partitioning._add_exclusions

    async def recorded(s: AsyncSession, plan: Any) -> None:
        added.append(plan.under_lock)
        await add(s, plan)

    monkeypatch.setattr(partitioning, "_add_exclusions", recorded)
    current = datetime.now(UTC).date().replace(day=1)
    await partitioning.ensure(session, _chat_group(), [current])
    assert added and all(added)


async def test_the_months_of_today_are_utc_whatever_the_session_time_zone(session: AsyncSession) -> None:
    await session.execute(text("SET LOCAL TimeZone = 'America/Los_Angeles'"))
    chat = await _conversation(session)
    # 23:30 on May 31st in Los Angeles is June 1st in UTC: the June partition holds it.
    at = datetime(2031, 6, 1, 6, 30, tzinfo=UTC)

    await ensure_conversation_partitions(session, today=date(2031, 6, 1))

    assert await _home(session, "passages", "id", await _passage(session, chat, at)) == "conv.passages_chat_2031_06"
