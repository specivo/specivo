"""Migration 0104 adds meetings, enables the module on existing projects and grants the permissions.

Seeded at 0103 with two projects and custom roles with ``view_issues``, with
``manage_wiki`` but no ``view_issues``, with neither, and with ``*``. After
the upgrade both projects have the module, the first role reads meetings,
the second reads and manages them, the third and the ``*`` role are
untouched, and the builtin roles get nothing. The downgrade drops the tables
and columns, the module rows and the three permission keys; upgrading again
gives the same state.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at
head, even when an assertion fails half-way. Rows it inserts are committed
for real and deleted at the end.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0104_meetings_core.py"
_KEYS = ("MGA", "MGB")
_ROLES = {
    "Mig0104 viewer": ["view_issues", "add_issues"],
    "Mig0104 wiki": ["view_wiki", "manage_wiki"],
    "Mig0104 neither": ["log_time"],
    "Mig0104 full": ["*"],
}
_MEETING_KEYS = {"view_meetings", "manage_meetings", "delete_meetings"}
_TABLES = ("meetings", "meeting_participants", "external_participants", "meeting_links")


def _revisions() -> tuple[str, str]:
    source = _MIGRATION.read_text(encoding="utf-8")
    revision = re.search(r'^revision = "([^"]+)"', source, re.M)
    down = re.search(r'^down_revision = "([^"]+)"', source, re.M)
    assert revision and down
    return revision.group(1), down.group(1)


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
    for key in _KEYS:
        await _execute("DELETE FROM projects WHERE key = :key", key=key)
    for name in _ROLES:
        await _execute("DELETE FROM roles WHERE name = :name", name=name)
    await _execute("DELETE FROM users WHERE login = 'mig0104_reader'")


async def _seed() -> None:
    for key in _KEYS:
        await _execute(
            "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
            " VALUES (:name, :ident, :key, :path, 1, false, false, 0)",
            name=f"Migration {key}",
            ident=key.lower(),
            key=key,
            path=key.lower(),
        )
        await _execute(
            "INSERT INTO enabled_modules (project_id, name) SELECT id, 'issue_tracking' FROM projects WHERE key = :k",
            k=key,
        )
    for name, permissions in _ROLES.items():
        await _execute(
            "INSERT INTO roles (name, position, assignable, builtin, permissions, issues_visibility)"
            " VALUES (:name, 90, true, 0, CAST(:perms AS jsonb), 'default')",
            name=name,
            perms=json.dumps(permissions),
        )


async def _permissions() -> dict[str, set[str]]:
    rows = await _execute("SELECT name, permissions FROM roles WHERE name LIKE 'Mig0104 %'")
    return {name: set(perms) for name, perms in rows}


async def _builtin_meeting_keys() -> int:
    return (
        await _execute(
            "SELECT count(*) FROM roles WHERE builtin > 0 AND permissions ?| array['view_meetings','manage_meetings']"
        )
    )[0][0]


async def _modules() -> set[str]:
    rows = await _execute(
        "SELECT p.key FROM enabled_modules m JOIN projects p ON p.id = m.project_id"
        " WHERE m.name = 'meetings' AND p.key IN ('MGA', 'MGB')"
    )
    return {r[0] for r in rows}


async def _tables() -> set[str]:
    rows = await _execute(
        "SELECT table_name FROM information_schema.tables WHERE table_name IN"
        " ('meetings', 'meeting_participants', 'external_participants', 'meeting_links')"
    )
    return {r[0] for r in rows}


async def _column(table: str, column: str) -> bool:
    rows = await _execute(
        "SELECT 1 FROM information_schema.columns WHERE table_name = :t AND column_name = :c", t=table, c=column
    )
    return bool(rows)


async def _assert_upgraded() -> None:
    assert await _tables() == set(_TABLES)
    assert await _column("projects", "meeting_sequence")
    assert await _column("notifications", "meeting_id")
    assert await _modules() == set(_KEYS)
    perms = await _permissions()
    assert perms["Mig0104 viewer"] == {"view_issues", "add_issues", "view_meetings"}
    assert perms["Mig0104 wiki"] == {"view_wiki", "manage_wiki", "view_meetings", "manage_meetings"}
    assert perms["Mig0104 neither"] == {"log_time"}
    assert perms["Mig0104 full"] == {"*"}
    assert await _builtin_meeting_keys() == 0


async def test_upgrade_grants_and_enables_and_the_downgrade_removes_everything() -> None:
    revision, down = _revisions()
    await _cleanup()
    try:
        _alembic("downgrade", down)
        assert await _tables() == set()
        await _seed()

        _alembic("upgrade", revision)
        await _assert_upgraded()
        # A meeting notification and a meeting exist when going down.
        await _execute(
            # conversation_id is a plain column (its schema comes with 0105); any unused id will do here.
            "INSERT INTO meetings (project_id, number, title, starts_at, lock_version, conversation_id)"
            " SELECT id, 1, 'Kick-off', now(), 1, 9010401 FROM projects WHERE key = 'MGA'"
        )
        await _execute(
            "INSERT INTO users (login, email, display_name, status, is_admin)"
            " VALUES ('mig0104_reader', 'reader@example.com', 'Reader', 'active', false)"
        )
        await _execute(
            "INSERT INTO notifications (user_id, kind, reason, project_id, meeting_id, group_key)"
            " SELECT u.id, 'meeting', 'participant', m.project_id, m.id, 'meeting:meeting:' || m.id"
            " FROM users u, meetings m WHERE u.login = 'mig0104_reader'"
        )

        _alembic("downgrade", down)
        assert await _tables() == set()
        assert (await _execute("SELECT count(*) FROM notifications WHERE kind = 'meeting'"))[0][0] == 0
        assert not await _column("projects", "meeting_sequence")
        assert not await _column("notifications", "meeting_id")
        assert await _modules() == set()
        for name, perms in (await _permissions()).items():
            assert not perms & _MEETING_KEYS, name
        assert (await _execute("SELECT count(*) FROM roles WHERE permissions ?| array['view_meetings']"))[0][0] == 0

        _alembic("upgrade", revision)
        await _assert_upgraded()
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
