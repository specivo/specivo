"""How a month partition of the passage tables is attached next to a default partition, against PostgreSQL.

``specivo.core.partitioning`` first adds ``CHECK (NOT (the month)) NOT VALID``
to each default (an instant lock), validates it (a scan that blocks no
reader or writer), and attaches the month, which then skips its own scan of
the default. Rows of the month waiting in a default go through a holding
table. These tests read PostgreSQL's own word for the skipped scan (its
DEBUG1 notice), and look at the locks from a second connection while the
scan runs.

Serial: the DDL locks the shared passage tables. Most tests run in a
transaction that is rolled back; the lock tests need each step committed
(the daily task's mode), so they commit and drop the ``chat`` partitions they
made afterwards (a fresh database has none).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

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
            for table in reversed(TABLES):  # the tables that point at others first
                if await partitioning.exists(s, f"conv.{table}_chat"):
                    # Detached first: a referenced partition cannot be dropped while it is attached.
                    await s.execute(text(f"ALTER TABLE conv.{table} DETACH PARTITION conv.{table}_chat"))
            for table in reversed(TABLES):
                await s.execute(text(f"DROP TABLE IF EXISTS conv.{table}_chat"))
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
    assert set((await _homes(session, history)).values()) == {f"conv.{table}_chat_2026_05" for table in TABLES[1:]}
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

    monkeypatch.setattr(partitioning, "_attach_month", broken)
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
    validate = partitioning._validate

    async def watched(session: AsyncSession, plan: Any) -> None:
        await validate(session, plan)
        pid = int(await session.scalar(text("SELECT pg_backend_pid()")) or 0)
        async with db_engine.connect() as conn:
            other = AsyncSession(bind=conn)
            await other.execute(text("SET lock_timeout = '500ms'"))
            seen.append(
                {
                    "modes": await _locks_of(other, pid, "conv.passages_chat_default"),
                    # The rows sit in the holding table until the step commits: readers see them in the default.
                    "read": await other.scalar(
                        text("SELECT count(*) FROM conv.passages_chat_default WHERE id = :id"), {"id": passage}
                    ),
                }
            )

    monkeypatch.setattr(partitioning, "_validate", watched)
    created = await _ensure_chat(committed, MAY_TO_AUGUST)

    assert created == [f"conv.{table}_chat_2026_05" for table in TABLES]
    assert seen
    assert "AccessExclusiveLock" not in seen[0]["modes"]
    assert "ExclusiveLock" in seen[0]["modes"]  # writers of the default wait for the step, readers do not
    assert seen[0]["read"] == 1
    assert await _home(committed, "passages", "id", passage) == "conv.passages_chat_2026_05"


async def test_the_months_of_today_are_utc_whatever_the_session_time_zone(session: AsyncSession) -> None:
    await session.execute(text("SET LOCAL TimeZone = 'America/Los_Angeles'"))
    chat = await _conversation(session)
    # 23:30 on May 31st in Los Angeles is June 1st in UTC: the June partition holds it.
    at = datetime(2031, 6, 1, 6, 30, tzinfo=UTC)

    await ensure_conversation_partitions(session, today=date(2031, 6, 1))

    assert await _home(session, "passages", "id", await _passage(session, chat, at)) == "conv.passages_chat_2031_06"
