"""Round-trip populated AI usage tables through the monthly partition swap."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from specivo.services.ai_usage_rollup import compact_rollup

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LOGIN = "migration-partition-user"
_INSERT = """INSERT INTO ai_usage_entries
    (user_id, reporter_user_id, source, tool_slug, model, usage_date, input, idempotency_key,
     cost_type, cost_basis, priced_at)
    VALUES (:user, :user, 'manual', 'claude-code', 'Partition check', CAST(:day AS date), :tokens, :key,
            'free', 'unpriced', now()) RETURNING id"""
_DAYS = ("2024-01-03", "2024-03-08", "2024-04-04", "9999-12-05")
_EVENTS = ("insert", "update", "delete", "truncate")


def _alembic(command: str, revision: str, *, error: str | None = None) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", command, revision],
        cwd=_REPO_ROOT,
        capture_output=True,
        timeout=60 if error is not None else None,
        text=True,
        check=False,
    )
    if error is None:
        assert result.returncode == 0, result.stdout + result.stderr
    else:
        assert result.returncode != 0, result.stdout + result.stderr
        assert error in result.stderr


async def _rows(sql: str, **params: object) -> list[Any]:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _entry(user: int, day: str, index: int) -> int:
    [(entry_id,)] = await _rows(
        _INSERT, user=user, day=date.fromisoformat(day), tokens=index * 10, key=f"migration-entry-{index}"
    )
    return int(entry_id)


async def _compact() -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with AsyncSession(engine) as session:
            await compact_rollup(session)
            await session.commit()
    finally:
        await engine.dispose()


async def _add_dependents(user: int, activity_entry: int, claim_entry: int) -> None:
    await _rows(
        "INSERT INTO agent_work_activities"
        " (user_id, reporter_user_id, usage_entry_id, tool_slug, idempotency_key,"
        " external_session_id, usage_date, level, activity_version)"
        " VALUES (:u, :u, :e, 'claude-code', 'migration-activity', 'migration-session', DATE '2024-01-03',"
        " 'counts', 1)",
        u=user,
        e=activity_entry,
    )
    [(claim_id,)] = await _rows(
        "INSERT INTO ai_reimbursement_claims (user_id, month, total_amount, total_currency, computed_at)"
        " VALUES (:u, DATE '2024-03-01', 1, 'USD', now()) RETURNING id",
        u=user,
    )
    await _rows(
        "INSERT INTO ai_reimbursement_claim_entries"
        " (claim_id, entry_id, revision, fingerprint, usage_date, tool_slug, model, payer, cost_type,"
        " share, currency, marginal_amount, seat_amount, reimbursable_amount)"
        " VALUES (:c, :e, 1, 'migration-snapshot', DATE '2024-03-08', 'claude-code', 'Partition check',"
        " 'employee', 'free', 1, 'USD', 1, 0, 1)",
        c=claim_id,
        e=claim_entry,
    )


async def _check_rows(user: int, ids: list[int], *, partitioned: bool) -> None:
    locations = (
        ["ai_usage_entries_2024_01", "ai_usage_entries_2024_03", "ai_usage_entries_2024_04", "ai_usage_entries_default"]
        if partitioned
        else ["ai_usage_entries"] * len(ids)
    )
    assert await _rows(
        "SELECT id, tableoid::regclass::text FROM ai_usage_entries WHERE user_id = :u ORDER BY id", u=user
    ) == list(zip(ids, locations, strict=True))
    assert await _rows("SELECT usage_entry_id FROM agent_work_activities WHERE user_id = :u", u=user) == [(ids[0],)]
    assert await _rows(
        "SELECT e.entry_id FROM ai_reimbursement_claim_entries e"
        " JOIN ai_reimbursement_claims c ON c.id = e.claim_id WHERE c.user_id = :u",
        u=user,
    ) == [(ids[1],)]
    assert await _rows(
        "SELECT sum(entries), sum(input) FROM ai_usage_daily WHERE user_id = :u"
        " UNION ALL SELECT sum(entries), sum(input) FROM ai_usage_daily_delta WHERE user_id = :u",
        u=user,
    ) == [(2, 30), (2, 70)]


async def _check_schema(*, partitioned: bool) -> None:
    target = "ai_usage_entry_keys" if partitioned else "ai_usage_entries"
    assert await _rows(
        "SELECT conname, confrelid::regclass::text, confdeltype::text, convalidated FROM pg_constraint"
        " WHERE conname IN ('migration_usage_entry_fk', 'ai_reimbursement_claim_entries_entry_id_fkey')"
        " ORDER BY conname"
    ) == [
        ("ai_reimbursement_claim_entries_entry_id_fkey", target, "n", True),
        ("migration_usage_entry_fk", target, "c", True),
    ]
    assert await _rows(
        "SELECT col_description(attrelid, attnum) FROM pg_attribute"
        " WHERE attrelid = 'ai_usage_entries'::regclass AND attname = 'input'"
    ) == [("Recorded input tokens",)]
    triggers = await _rows(
        "SELECT tgname FROM pg_trigger WHERE tgrelid = 'ai_usage_entries'::regclass AND NOT tgisinternal"
    )
    expected = {f"ai_usage_daily_on_{event}" for event in _EVENTS}
    if partitioned:
        expected.update(f"ai_usage_entry_keys_{event}" for event in _EVENTS)
    assert {name for (name,) in triggers} == expected
    dedup = await _rows(
        "SELECT indisunique, indnkeyatts FROM pg_index WHERE indexrelid = 'uq_ai_usage_entries_user_key'::regclass"
    )
    assert dedup == [(True, 3 if partitioned else 2)]


async def _check_round_trip(user: int, ids: list[int]) -> None:
    [(previous,)] = await _rows("SELECT nextval('ai_usage_entries_id_seq')")
    for command, revision, partitioned in (
        ("upgrade", "0168", True),
        ("downgrade", "0167", False),
        ("upgrade", "0168", True),
    ):
        _alembic(command, revision)
        await _check_schema(partitioned=partitioned)
        await _check_rows(user, ids, partitioned=partitioned)
        [(new_id,)] = await _rows("SELECT nextval('ai_usage_entries_id_seq')")
        assert new_id == previous + 1
        previous = new_id
        dedup = "uq_ai_usage_entry_keys_user_key" if partitioned else "uq_ai_usage_entries_user_key"
        with pytest.raises(IntegrityError, match=dedup):
            await _entry(user, "2024-02-04", 1)
        previous += 1  # PostgreSQL consumes a sequence value even when an insert fails.


async def test_populated_usage_tables_round_trip() -> None:
    user = None
    renamed_fk = False
    _alembic("downgrade", "0167")
    try:
        [(user,)] = await _rows(
            "INSERT INTO users (login, email, display_name) VALUES (:login, :email, 'Partition Check') RETURNING id",
            login=_LOGIN,
            email=f"{_LOGIN}@example.com",
        )
        await _rows(
            "ALTER TABLE agent_work_activities RENAME CONSTRAINT agent_work_activities_usage_entry_id_fkey"
            " TO migration_usage_entry_fk"
        )
        renamed_fk = True
        await _rows("COMMENT ON COLUMN ai_usage_entries.input IS 'Recorded input tokens'")
        ids = [await _entry(user, day, i) for i, day in enumerate(_DAYS[:2], 1)]
        await _compact()
        ids.extend([await _entry(user, day, i) for i, day in enumerate(_DAYS[2:], 3)])
        await _add_dependents(user, ids[0], ids[1])

        await _check_round_trip(user, ids)
    finally:
        if renamed_fk:
            await _rows(
                "ALTER TABLE agent_work_activities RENAME CONSTRAINT migration_usage_entry_fk"
                " TO agent_work_activities_usage_entry_id_fkey"
            )
        await _rows("COMMENT ON COLUMN ai_usage_entries.input IS NULL")
        if user is not None:
            await _rows("DELETE FROM ai_reimbursement_claims WHERE user_id = :u", u=user)
            await _rows("DELETE FROM ai_usage_entries WHERE user_id = :u", u=user)
            await _rows("DELETE FROM ai_usage_daily WHERE user_id = :u", u=user)
            await _rows("DELETE FROM ai_usage_daily_delta WHERE user_id = :u", u=user)
            await _rows("DELETE FROM users WHERE id = :u", u=user)
        _alembic("upgrade", "head")


async def test_partition_swap_names_the_locked_dependent_table() -> None:
    _alembic("downgrade", "0167")
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as blocker:
            await blocker.execute(text("LOCK TABLE agent_work_activities IN ACCESS SHARE MODE"))
            _alembic(
                "upgrade",
                "0168",
                error="another session holds a lock on public.agent_work_activities; retry when idle",
            )
        assert await _rows("SELECT version_num FROM alembic_version") == [("0167",)]
        assert await _rows("SELECT relkind::text FROM pg_class WHERE oid = 'ai_usage_entries'::regclass") == [("r",)]
    finally:
        await engine.dispose()
        _alembic("upgrade", "head")
