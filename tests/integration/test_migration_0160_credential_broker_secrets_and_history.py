"""Migration 0160: sealed external system secrets, credential history kept past a system, unique token hashes.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. Rows written at 0159 (a system
with secrets in its plaintext config, one without, and credential audit rows)
come out of the upgrade with the secrets sealed and masked, ``system_name``
filled and the new foreign key; the downgrade puts the plaintext back, drops a
row whose system is gone, and restores the old schema; a second upgrade seals
again. The upgrade always ends at head, and the rows the test wrote are
deleted, even when an assertion fails.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from specivo.services.external_system_config import SECRET_MASK, unseal_config

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PREFIX = "migration-0160"
_SECRET_CONFIG = {"url": "https://git.example", "api_token": "sample-token", "app": {"id": 7, "client_secret": "s2"}}
_MASKED = {"url": "https://git.example", "api_token": SECRET_MASK, "app": {"id": 7, "client_secret": SECRET_MASK}}
_PLAIN_CONFIG = {"url": "https://other.example"}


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


async def _execute(sql: str, params: dict | None = None) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"]).execution_options(isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            result = await conn.execute(text(sql), params or {})
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _seed() -> dict[str, int]:
    [(user,)] = await _execute(
        "INSERT INTO users (login, email, display_name, is_service_account) VALUES (:l, :e, :l, true) RETURNING id",
        {"l": _PREFIX, "e": f"{_PREFIX}@example.com"},
    )
    ids = {"user": user}
    for key, name, config in (("secret", "-secret", _SECRET_CONFIG), ("plain", "-plain", _PLAIN_CONFIG)):
        [(ids[key],)] = await _execute(
            "INSERT INTO external_systems (system_type, name, config) VALUES ('gitlab', :n, CAST(:c AS jsonb))"
            " RETURNING id",
            {"n": _PREFIX + name, "c": json.dumps(config)},
        )
    for system in (ids["secret"], ids["plain"]):
        await _execute(
            "INSERT INTO credential_audit_logs (system_id, agent_user_id, action, details)"
            " VALUES (:s, :u, 'issued', '{}')",
            {"s": system, "u": user},
        )
    return ids


async def _systems() -> dict[str, tuple[dict, str | None]]:
    rows = await _execute(
        "SELECT name, config, config_secrets_encrypted FROM external_systems WHERE name LIKE :p",
        {"p": _PREFIX + "%"},
    )
    return {name.removeprefix(_PREFIX + "-"): (config, sealed) for name, config, sealed in rows}


async def _audit(user: int, *, with_name: bool) -> list[tuple]:
    name = ", system_name" if with_name else ""
    return await _execute(
        f"SELECT system_id{name} FROM credential_audit_logs WHERE agent_user_id = :u ORDER BY id", {"u": user}
    )


async def _schema() -> dict[str, object]:
    [(nullable, on_delete, unique)] = await _execute(
        "SELECT (SELECT is_nullable FROM information_schema.columns"
        "        WHERE table_name = 'credential_audit_logs' AND column_name = 'system_id'),"
        " (SELECT confdeltype::text FROM pg_constraint WHERE conrelid = 'credential_audit_logs'::regclass"
        "        AND confrelid = 'external_systems'::regclass),"
        " (SELECT indisunique FROM pg_index WHERE indexrelid = 'ix_issued_credentials_token_hash'::regclass)"
    )
    return {"system_id nullable": nullable, "on delete": on_delete, "token unique": unique}


async def _cleanup() -> None:
    await _execute("DELETE FROM external_systems WHERE name LIKE :p", {"p": _PREFIX + "%"})
    await _execute("DELETE FROM users WHERE login = :l", {"l": _PREFIX})


async def test_upgrade_seals_secrets_and_keeps_history_and_downgrade_restores_both() -> None:
    _alembic("downgrade", "0159")
    try:
        ids = await _seed()
        assert await _schema() == {"system_id nullable": "NO", "on delete": "c", "token unique": False}

        _alembic("upgrade", "0160")
        assert await _schema() == {"system_id nullable": "YES", "on delete": "n", "token unique": True}
        systems = await _systems()
        masked, sealed = systems["secret"]
        assert masked == _MASKED
        assert sealed is not None and "sample-token" not in sealed
        assert unseal_config(masked, sealed) == _SECRET_CONFIG
        assert systems["plain"] == (_PLAIN_CONFIG, None)
        assert await _audit(ids["user"], with_name=True) == [
            (ids["secret"], _PREFIX + "-secret"),
            (ids["plain"], _PREFIX + "-plain"),
        ]

        # Deleting a system keeps its row; the downgrade drops it, as the old CASCADE would have.
        await _execute("DELETE FROM external_systems WHERE id = :i", {"i": ids["plain"]})
        assert await _audit(ids["user"], with_name=True) == [
            (ids["secret"], _PREFIX + "-secret"),
            (None, _PREFIX + "-plain"),
        ]

        _alembic("downgrade", "0159")
        assert await _schema() == {"system_id nullable": "NO", "on delete": "c", "token unique": False}
        [(config,)] = await _execute("SELECT config FROM external_systems WHERE id = :i", {"i": ids["secret"]})
        assert config == _SECRET_CONFIG
        assert await _audit(ids["user"], with_name=False) == [(ids["secret"],)]

        _alembic("upgrade", "0160")
        masked, sealed = (await _systems())["secret"]
        assert masked == _MASKED
        assert unseal_config(masked, sealed) == _SECRET_CONFIG
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
