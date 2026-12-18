"""Migration 0160: secrets moved out of external system settings and sealed; credential history kept.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. Rows written at 0159 (systems
whose plaintext ``config`` holds secrets by name, in lists and in URLs, one
whose ``config`` is not an object, one without secrets, and credential audit
rows) come out of the upgrade with the secrets sealed under their paths and
removed from ``config``, ``system_name`` and ``agent_login`` filled and the
new foreign keys. A downgrade under another ``SECRET_KEY`` fails, changes
nothing and prints no secret; the real downgrade puts every value back exactly
where it was and drops a row whose system is gone; a second upgrade seals
again. The upgrade always ends at head, and the rows the test wrote are
deleted, even when an assertion fails.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from specivo.services.external_system_config import find_secret, unseal_secrets

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PREFIX = "migration-0160"
_SECRET_CONFIG = {
    "url": "https://git.example",
    "api_token": "sample-token",
    "app": {"id": 7, "client_secret": "sample-client-secret", "nested": {"keep": True}},
    "webhooks": [{"url": "https://a.example", "secret": "sample-hook-secret"}],
    "db": {"host": "db.example", "url": "postgres://u:sample-db-pass@db.example/x"},
    "private_key": {"pem": "sample-pem"},
}
_KEPT = {"url": "https://git.example", "app": {"id": 7, "nested": {"keep": True}}, "db": {"host": "db.example"}}
_SEALED = {
    "api_token": "sample-token",
    "app.client_secret": "sample-client-secret",
    "webhooks": json.dumps([{"url": "https://a.example", "secret": "sample-hook-secret"}]),
    "db.url": "postgres://u:sample-db-pass@db.example/x",
    "private_key": json.dumps({"pem": "sample-pem"}),
}
_ODD_CONFIG = ["https://u:sample-odd@h.example"]
_PLAIN_CONFIG = {"url": "https://other.example"}
_PLAINTEXT = (
    "sample-token",
    "sample-client-secret",
    "sample-hook-secret",
    "sample-db-pass",
    "sample-pem",
    "sample-odd",
)


def _alembic(*args: str, secret_key: str | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if secret_key is not None:
        env["SECRET_KEY"] = secret_key
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _ok(*args: str) -> None:
    result = _alembic(*args)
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
    for key, config in (("secret", _SECRET_CONFIG), ("odd", _ODD_CONFIG), ("plain", _PLAIN_CONFIG)):
        [(ids[key],)] = await _execute(
            "INSERT INTO external_systems (system_type, name, config) VALUES ('gitlab', :n, CAST(:c AS jsonb))"
            " RETURNING id",
            {"n": f"{_PREFIX}-{key}", "c": json.dumps(config)},
        )
    for system in (ids["secret"], ids["plain"]):
        await _execute(
            "INSERT INTO credential_audit_logs (system_id, agent_user_id, action, details)"
            " VALUES (:s, :u, 'issued', '{}')",
            {"s": system, "u": user},
        )
    return ids


async def _configs() -> dict[str, Any]:
    rows = await _execute("SELECT name, config FROM external_systems WHERE name LIKE :p", {"p": _PREFIX + "%"})
    return {name.removeprefix(_PREFIX + "-"): config for name, config in rows}


async def _sealed(key: str) -> tuple[Any, list[str], str | None]:
    [row] = await _execute(
        "SELECT config, secret_names, config_secrets_encrypted FROM external_systems WHERE name = :n",
        {"n": f"{_PREFIX}-{key}"},
    )
    return row[0], list(row[1]), row[2]


async def _audit(user: int, columns: str) -> list[tuple]:
    return await _execute(
        f"SELECT {columns} FROM credential_audit_logs WHERE agent_user_id = :u ORDER BY id", {"u": user}
    )


async def _schema() -> dict[str, object]:
    rows = await _execute(
        "SELECT a.attname, NOT a.attnotnull, c.confdeltype::text FROM pg_constraint c"
        " JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]"
        " WHERE c.conrelid = 'credential_audit_logs'::regclass AND c.contype = 'f'"
        " AND a.attname IN ('system_id', 'agent_user_id') ORDER BY a.attname"
    )
    [(unique,)] = await _execute(
        "SELECT indisunique FROM pg_index WHERE indexrelid = 'ix_issued_credentials_token_hash'::regclass"
    )
    return {"fks": [tuple(r) for r in rows], "token unique": unique}


_OLD = {"fks": [("agent_user_id", False, "c"), ("system_id", False, "c")], "token unique": False}
_NEW = {"fks": [("agent_user_id", True, "n"), ("system_id", True, "n")], "token unique": True}


async def _cleanup() -> None:
    await _execute("DELETE FROM external_systems WHERE name LIKE :p", {"p": _PREFIX + "%"})
    await _execute("DELETE FROM users WHERE login = :l", {"l": _PREFIX})


async def _assert_sealed(*, plain: bool = True) -> None:
    config, names, sealed = await _sealed("secret")
    assert config == _KEPT and find_secret(config) is None
    assert names == sorted(_SEALED)
    assert sealed is not None and not any(p in sealed for p in _PLAINTEXT)
    assert unseal_secrets(sealed) == _SEALED
    config, names, sealed = await _sealed("odd")
    assert (config, names, unseal_secrets(sealed)) == ({}, ["config"], {"config": json.dumps(_ODD_CONFIG)})
    if plain:
        assert await _sealed("plain") == (_PLAIN_CONFIG, [], None)


async def test_upgrade_seals_secrets_and_keeps_history_and_downgrade_restores_both() -> None:
    _ok("downgrade", "0159")
    try:
        ids = await _seed()
        assert await _schema() == _OLD

        _ok("upgrade", "0160")
        assert await _schema() == _NEW
        await _assert_sealed()
        assert await _audit(ids["user"], "system_id, system_name, agent_login") == [
            (ids["secret"], f"{_PREFIX}-secret", _PREFIX),
            (ids["plain"], f"{_PREFIX}-plain", _PREFIX),
        ]

        # Deleting a system keeps its row; the downgrade drops it, as the old CASCADE would have.
        await _execute("DELETE FROM external_systems WHERE id = :i", {"i": ids["plain"]})
        assert await _audit(ids["user"], "system_id, system_name") == [
            (ids["secret"], f"{_PREFIX}-secret"),
            (None, f"{_PREFIX}-plain"),
        ]

        # Under another SECRET_KEY the downgrade fails before changing anything, and prints no secret.
        failed = _alembic("downgrade", "0159", secret_key="another-secret-key-for-migration-0160-test-0123456789")
        assert failed.returncode != 0
        assert not any(p in failed.stdout + failed.stderr for p in _PLAINTEXT)
        assert await _execute("SELECT version_num FROM alembic_version") == [("0160",)]
        assert await _schema() == _NEW
        await _assert_sealed(plain=False)

        _ok("downgrade", "0159")
        assert await _schema() == _OLD
        configs = await _configs()
        assert (configs["secret"], configs["odd"]) == (_SECRET_CONFIG, _ODD_CONFIG)
        assert await _audit(ids["user"], "system_id") == [(ids["secret"],)]

        _ok("upgrade", "0160")
        await _execute(
            "INSERT INTO external_systems (system_type, name, config) VALUES ('gitlab', :n, CAST(:c AS jsonb))",
            {"n": f"{_PREFIX}-plain", "c": json.dumps(_PLAIN_CONFIG)},
        )
        await _assert_sealed()
    finally:
        _ok("upgrade", "head")
        await _cleanup()
