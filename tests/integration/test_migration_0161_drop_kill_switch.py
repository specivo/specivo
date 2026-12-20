"""Migration 0161 drops the kill switch tables and ``hermes_receivers.killed_at``, and round-trips.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at head,
even when an assertion fails half-way. Rows it inserts are committed for real
and deleted at the end.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LOGIN = "migdropkill_owner"


def _alembic(*args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=_REPO_ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


async def _execute(sql: str, **params) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _schema() -> tuple[bool, set[str]]:
    column = await _execute(
        "SELECT 1 FROM information_schema.columns WHERE table_name = 'hermes_receivers' AND column_name = 'killed_at'"
    )
    tables = await _execute(
        "SELECT table_name FROM information_schema.tables WHERE table_name IN ('kill_events', 'kill_trigger_configs')"
    )
    return bool(column), {name for (name,) in tables}


async def _receivers() -> dict[str, bool]:
    rows = await _execute(
        "SELECT r.name, r.is_active FROM hermes_receivers r JOIN users u ON u.id = r.user_id WHERE u.login = :login",
        login=_LOGIN,
    )
    return dict(rows)


async def _cleanup() -> None:
    await _execute(
        "DELETE FROM hermes_receivers WHERE user_id IN (SELECT id FROM users WHERE login = :login)", login=_LOGIN
    )
    await _execute("DELETE FROM users WHERE login = :login", login=_LOGIN)


async def test_kill_switch_schema_is_dropped_and_a_killed_receiver_stays_off() -> None:
    await _cleanup()
    try:
        _alembic("downgrade", "0160")
        assert await _schema() == (True, {"kill_events", "kill_trigger_configs"})
        await _execute(
            "INSERT INTO users (login, email, display_name) VALUES (:login, :email, 'K')",
            login=_LOGIN,
            email=f"{_LOGIN}@example.com",
        )
        for name, killed, token in (("live", "NULL", "a" * 43), ("killed", "now()", "b" * 43)):
            await _execute(
                "INSERT INTO hermes_receivers (user_id, name, token, secret, is_active, killed_at) "
                f"SELECT id, :name, :token, 'sealed', true, {killed} FROM users WHERE login = :login",
                name=name,
                token=token,
                login=_LOGIN,
            )

        _alembic("upgrade", "0161")
        assert await _schema() == (False, set())
        # A killed receiver is switched off before its kill mark goes; the other one is untouched.
        assert await _receivers() == {"live": True, "killed": False}

        _alembic("downgrade", "0160")
        assert await _schema() == (True, {"kill_events", "kill_trigger_configs"})
        assert await _receivers() == {"live": True, "killed": False}
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
