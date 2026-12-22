"""Migration 0149: the daily AI usage rollup is filled from the entries and kept in step; downgrade removes it.

Seeded at 0148 with entries of two keys, one of them twice, one excluded and
one with long-context tokens. After the upgrade the rollup holds exactly their
sums (the excluded entry left out), the triggers follow a new entry through
the delta log, their functions pin ``search_path``, and the new check refuses
a ``long_context`` the casts would fail on. The downgrade removes both tables,
the triggers, their functions and the check; upgrading again fills the rollup
again.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at
head, even when an assertion fails half-way. The rows it inserts are
committed for real and deleted at the end.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LOGIN = "m149-rollup-user"


def _alembic(*args: str, ok: bool = True) -> str:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=_REPO_ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout + result.stderr
    assert (result.returncode == 0) is ok, output
    return output


async def _execute(sql: str, **params: Any) -> list[Any]:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _user_id() -> int:
    rows = await _execute("SELECT id FROM users WHERE login = :login", login=_LOGIN)
    if rows:
        return int(rows[0][0])
    rows = await _execute(
        "INSERT INTO users (login, email, display_name) VALUES (:login, :email, 'Rollup Check') RETURNING id",
        login=_LOGIN,
        email=f"{_LOGIN}@example.com",
    )
    return int(rows[0][0])


async def _entry(user_id: int, model: str, api: str, *, excluded: bool = False, long_input: int | None = None) -> None:
    await _execute(
        "INSERT INTO ai_usage_entries (user_id, reporter_user_id, source, tool_slug, provider, model, usage_date,"
        " input, output, request_count, long_context, cost_type, priced_at, api_equivalent_amount,"
        " api_equivalent_currency, cost_basis, excluded_at)"
        " VALUES (:u, :u, 'manual', 'claude-code', 'testlab', :model, DATE '2026-02-03', 1000, 10, 2,"
        " CAST(:long AS jsonb), 'api', TIMESTAMPTZ '2026-02-03 00:00Z', CAST(:api AS numeric), 'USD',"
        " 'calculated', CASE WHEN :excluded THEN now() END)",
        u=user_id,
        model=model,
        api=api,
        excluded=excluded,
        long=None if long_input is None else f'{{"input": {long_input}}}',
    )


async def _rollup(user_id: int, *, deltas: bool = True) -> dict[str, tuple[int, int, int, Any]]:
    """Per model, the user's sums in the rollup plus (with *deltas*) the pending deltas."""
    pending = f" UNION ALL SELECT {_COLUMNS} FROM ai_usage_daily_delta" if deltas else ""
    rows = await _execute(
        "SELECT model, sum(entries), sum(input), sum(request_count), sum(api_equivalent_amount)"
        f" FROM (SELECT {_COLUMNS} FROM ai_usage_daily{pending}) u"
        " WHERE user_id = :u GROUP BY model HAVING sum(entries) <> 0",
        u=user_id,
    )
    return {model: (int(n), int(tokens), int(requests), str(api)) for model, n, tokens, requests, api in rows}


_COLUMNS = "user_id, model, entries, input, request_count, api_equivalent_amount"


async def _objects() -> set[str]:
    rows = await _execute(
        "SELECT relname FROM pg_class WHERE relname IN ('ai_usage_daily', 'ai_usage_daily_delta')"
        " UNION ALL SELECT tgname FROM pg_trigger WHERE tgname LIKE 'ai_usage_daily_%'"
        " UNION ALL SELECT proname FROM pg_proc WHERE proname LIKE 'ai_usage_daily_%'"
        " UNION ALL SELECT conname FROM pg_constraint WHERE conname = 'ck_ai_usage_entries_long_context_counts'"
    )
    return {str(name) for (name,) in rows}


async def _search_paths() -> set[str]:
    rows = await _execute("SELECT array_to_string(proconfig, ';') FROM pg_proc WHERE proname LIKE 'ai_usage_daily_%'")
    return {str(config) for (config,) in rows}


async def test_upgrade_fills_the_rollup_and_downgrade_removes_it() -> None:
    user_id: int | None = None
    _alembic("downgrade", "0148")
    try:
        user_id = await _user_id()
        assert await _objects() == set()
        await _entry(user_id, "m-a", "1.00000001")
        await _entry(user_id, "m-a", "2", long_input=500)
        await _entry(user_id, "m-a", "100", excluded=True)
        await _entry(user_id, "m-b", "0.5")

        _alembic("upgrade", "0149")
        assert await _objects() == {
            "ai_usage_daily",
            "ai_usage_daily_delta",
            "ck_ai_usage_entries_long_context_counts",
            *(f"ai_usage_daily_on_{e}" for e in ("insert", "update", "delete", "truncate")),
        }
        assert await _search_paths() == {"search_path=pg_catalog, public"}
        backfilled = {"m-a": (2, 2500, 4, "3.00000001"), "m-b": (1, 1000, 2, "0.50000000")}
        assert await _rollup(user_id, deltas=False) == backfilled
        assert await _rollup(user_id) == backfilled
        await _entry(user_id, "m-b", "0.25")
        assert (await _rollup(user_id, deltas=False))["m-b"] == (1, 1000, 2, "0.50000000")  # not compacted yet
        assert (await _rollup(user_id))["m-b"] == (2, 2000, 4, "0.75000000")
        for good in ("{}", "null", '{"input": 0, "output": 9999999999999, "reasoning": null}'):
            await _execute(
                "UPDATE ai_usage_entries SET long_context = CAST(:v AS jsonb)"
                " WHERE user_id = :u AND excluded_at IS NOT NULL",
                v=good,
                u=user_id,
            )
        for bad in (
            '{"input": 1.5}',
            '{"input": 1.0}',
            '{"input": "7"}',
            '{"input": -1}',
            '{"input": 10000000000000}',
            '[{"input": 1}]',
            '{"input": [1]}',
            '{"input": {"nested": 1}}',
            '{"input": true}',
        ):
            with pytest.raises(IntegrityError, match="ck_ai_usage_entries_long_context_counts"):
                await _execute(
                    "UPDATE ai_usage_entries SET long_context = CAST(:v AS jsonb) WHERE user_id = :u", v=bad, u=user_id
                )

        _alembic("downgrade", "0148")
        assert await _objects() == set()

        _alembic("upgrade", "0149")
        assert (await _rollup(user_id))["m-b"] == (2, 2000, 4, "0.75000000")
    finally:
        _alembic("upgrade", "head")
        if user_id is not None:
            await _execute("DELETE FROM ai_usage_entries WHERE user_id = :u", u=user_id)
            await _execute("DELETE FROM users WHERE id = :u", u=user_id)
    assert await _rollup(user_id) == {}


async def test_upgrade_stops_with_the_ids_of_entries_the_check_would_refuse() -> None:
    """A long_context written by hand at 0148 (no check yet): the upgrade names the row and changes nothing."""
    user_id: int | None = None
    _alembic("downgrade", "0148")
    try:
        user_id = await _user_id()
        await _entry(user_id, "m-bad", "1")
        await _execute("UPDATE ai_usage_entries SET long_context = '{\"input\": 1.5}' WHERE user_id = :u", u=user_id)
        (bad_id,) = (await _execute("SELECT id FROM ai_usage_entries WHERE user_id = :u", u=user_id))[0]

        output = _alembic("upgrade", "0149", ok=False)
        assert f"ids: {bad_id}" in output
        assert "SET long_context = NULL WHERE id IN" in output
        assert await _objects() == set()  # the whole upgrade rolled back

        await _execute("UPDATE ai_usage_entries SET long_context = NULL WHERE id = :i", i=bad_id)
        _alembic("upgrade", "0149")
        assert (await _rollup(user_id))["m-bad"][0] == 1
    finally:
        _alembic("upgrade", "head")
        if user_id is not None:
            await _execute("DELETE FROM ai_usage_entries WHERE user_id = :u", u=user_id)
            await _execute("DELETE FROM users WHERE id = :u", u=user_id)


async def _long_context_check() -> tuple[str, bool]:
    [(definition, validated)] = await _execute(
        "SELECT pg_get_constraintdef(oid), convalidated FROM pg_constraint"
        " WHERE conrelid = 'ai_usage_entries'::regclass AND conname = 'ck_ai_usage_entries_long_context_counts'"
    )
    return str(definition), bool(validated)


async def test_portable_check_replaces_the_shipped_constraint_without_changing_rows() -> None:
    [(version,)] = await _execute("SELECT current_setting('server_version_num')::int")
    if version < 170000:
        pytest.skip("The constraint restored by the downgrade requires PostgreSQL 17 or newer")

    user_id = await _user_id()
    try:
        _alembic("downgrade", "0163")
        portable, validated = await _long_context_check()
        assert "jsonb_path_query_array" in portable
        assert validated
        await _entry(user_id, "portable-check", "1", long_input=1234)

        _alembic("downgrade", "-1")
        legacy, validated = await _long_context_check()
        assert ".string()" in legacy
        assert validated

        _alembic("upgrade", "0163")
        assert await _long_context_check() == (portable, True)
        assert (
            await _execute("SELECT long_context->>'input' FROM ai_usage_entries WHERE user_id = :u", u=user_id)
        ) == [("1234",)]
        for invalid in ('{"input":"1"}', '{"input":1.5}', '{"input":10000000000000}'):
            with pytest.raises(IntegrityError, match="ck_ai_usage_entries_long_context_counts"):
                await _execute(
                    "UPDATE ai_usage_entries SET long_context = CAST(:invalid AS jsonb) WHERE user_id = :u",
                    invalid=invalid,
                    u=user_id,
                )
    finally:
        _alembic("upgrade", "head")
        await _execute("DELETE FROM ai_usage_entries WHERE user_id = :u", u=user_id)
        await _execute("DELETE FROM users WHERE id = :u", u=user_id)
