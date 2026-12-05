"""Migration 0126 adds the decision log, and its downgrade strips ``manage_decisions`` from every role.

Seeded at 0125 with a project and a custom role. The upgrade creates the
three tables and ``projects.decision_sequence`` and grants the permission to
no role; a role given it afterwards (as an administrator would) loses it on
the downgrade, which also drops a stored decision with its tables. Upgrading
again gives the same state.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at
head, even when an assertion fails half-way. Rows it inserts are committed
for real and deleted at the end.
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

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_KEY = "MGD"
_ROLE = "Mig0126 recorder"
_TABLES = {"decisions", "decision_deciders", "decision_links"}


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


async def _cleanup() -> None:
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    await _execute("DELETE FROM roles WHERE name = :name", name=_ROLE)
    await _execute("DELETE FROM users WHERE login = 'mig0126_author'")


async def _tables() -> set[str]:
    rows = await _execute(
        "SELECT table_name FROM information_schema.tables WHERE table_name IN"
        " ('decisions', 'decision_deciders', 'decision_links')"
    )
    return {r[0] for r in rows}


async def _has_sequence() -> bool:
    rows = await _execute(
        "SELECT 1 FROM information_schema.columns WHERE table_name = 'projects' AND column_name = 'decision_sequence'"
    )
    return bool(rows)


async def _role_permissions() -> set[str]:
    rows = await _execute("SELECT permissions FROM roles WHERE name = :name", name=_ROLE)
    return set(rows[0][0])


async def _roles_holding() -> int:
    return (await _execute("SELECT count(*) FROM roles WHERE permissions ? 'manage_decisions'"))[0][0]


async def test_upgrade_creates_the_log_and_the_downgrade_strips_the_permission() -> None:
    await _cleanup()
    try:
        _alembic("downgrade", "0125")
        assert await _tables() == set()
        assert not await _has_sequence()
        await _execute(
            "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
            " VALUES ('Migration MGD', 'mgd', :key, 'mgd', 1, false, false, 0)",
            key=_KEY,
        )
        await _execute(
            "INSERT INTO roles (name, position, assignable, builtin, permissions, issues_visibility)"
            " VALUES (:name, 90, true, 0, CAST(:perms AS jsonb), 'default')",
            name=_ROLE,
            perms=json.dumps(["view_issues", "manage_wiki"]),
        )
        before = await _roles_holding()

        _alembic("upgrade", "0126")
        assert await _tables() == _TABLES
        assert await _has_sequence()
        assert await _role_permissions() == {"view_issues", "manage_wiki"}
        assert await _roles_holding() == before
        await _execute(
            "UPDATE roles SET permissions = permissions || '[\"manage_decisions\"]'::jsonb WHERE name = :name",
            name=_ROLE,
        )
        await _execute(
            "INSERT INTO users (login, email, display_name, status, is_admin)"
            " VALUES ('mig0126_author', 'author@example.com', 'Author', 'active', false)"
        )
        await _execute(
            "INSERT INTO decisions (project_id, number, title, statement, author_id, origin, lock_version)"
            " SELECT p.id, 1, 'Use PostgreSQL', 'One server.', u.id, 'person', 1"
            " FROM projects p, users u WHERE p.key = :key AND u.login = 'mig0126_author'",
            key=_KEY,
        )

        _alembic("downgrade", "0125")
        assert await _tables() == set()
        assert not await _has_sequence()
        assert await _role_permissions() == {"view_issues", "manage_wiki"}
        assert await _roles_holding() == 0

        _alembic("upgrade", "0126")
        assert await _tables() == _TABLES
        assert await _has_sequence()
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
