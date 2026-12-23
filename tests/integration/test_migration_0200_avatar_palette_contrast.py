"""Migration 0200 swaps the three default avatar colours below 4.5:1 for darker ones.

It rewrites the old values, case ignored, in the ``avatar_color_palette``
setting and in ``users.preferences ->> 'avatar_color'``, and the downgrade
writes them back. Other entries, other preference keys and a setting that is
not a JSON array stay as they are.

Runs Alembic in a subprocess against the test database (``serial``). The
upgrade always ends at head, even when an assertion fails half-way. Rows it
inserts are committed for real (Alembic runs on its own connection), so they
are deleted and the setting restored at the end.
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
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0200_avatar_palette_contrast.py"
_KEY = "avatar_color_palette"

# Old values in mixed case, a colour the migration does not know, and a non-string entry.
_OLD_PALETTE = ["#c49a3c", "#5b8c5a", "#B85C4A", 7, "#6B7B8D", "#5B8C5A"]
_NEW_PALETTE = ["#c49a3c", "#4F7D4E", "#B65947", 7, "#5F6F80", "#4F7D4E"]
_DOWN_PALETTE = ["#c49a3c", "#5B8C5A", "#B85C4A", 7, "#6B7B8D", "#5B8C5A"]

# login -> preferences before the upgrade
_USERS = {
    "mig0200_green": {"avatar_color": "#5b8c5a", "calendar_week_start": "monday"},
    "mig0200_slate": {"avatar_color": "#6B7B8D"},
    "mig0200_other": {"avatar_color": "#7B68AE"},
    "mig0200_none": {"calendar_week_start": "sunday"},
    "mig0200_number": {"avatar_color": 7},
    "mig0200_null": {"avatar_color": None},
}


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


async def _set_palette(value: str | None) -> None:
    if value is None:
        await _execute("DELETE FROM settings WHERE key = :key", key=_KEY)
        return
    await _execute(
        "INSERT INTO settings (key, value) VALUES (:key, :value) ON CONFLICT (key) DO UPDATE SET value = :value",
        key=_KEY,
        value=value,
    )


async def _palette() -> str | None:
    rows = await _execute("SELECT value FROM settings WHERE key = :key", key=_KEY)
    return rows[0][0] if rows else None


async def _preferences() -> dict[str, dict]:
    rows = await _execute("SELECT login, preferences FROM users WHERE login LIKE 'mig0200_%'")
    return dict(rows)


async def _insert_users() -> None:
    for login, preferences in _USERS.items():
        await _execute(
            "INSERT INTO users (login, email, display_name, password_hash, preferences)"
            " VALUES (:login, :email, :login, 'x', CAST(:preferences AS jsonb))",
            login=login,
            email=f"{login}@example.org",
            preferences=json.dumps(preferences),
        )


async def test_upgrade_swaps_the_old_colours_and_downgrade_restores_them() -> None:
    revision, down = _revisions()
    saved = await _palette()
    try:
        _alembic("downgrade", down)
        await _set_palette(json.dumps(_OLD_PALETTE))
        await _insert_users()

        _alembic("upgrade", revision)
        assert json.loads(await _palette() or "") == _NEW_PALETTE
        assert await _preferences() == {
            "mig0200_green": {"avatar_color": "#4F7D4E", "calendar_week_start": "monday"},
            "mig0200_slate": {"avatar_color": "#5F6F80"},
            "mig0200_other": {"avatar_color": "#7B68AE"},
            "mig0200_none": {"calendar_week_start": "sunday"},
            "mig0200_number": {"avatar_color": 7},
            "mig0200_null": {"avatar_color": None},
        }

        _alembic("downgrade", down)
        assert json.loads(await _palette() or "") == _DOWN_PALETTE
        assert await _preferences() == {
            "mig0200_green": {"avatar_color": "#5B8C5A", "calendar_week_start": "monday"},
            "mig0200_slate": {"avatar_color": "#6B7B8D"},
            "mig0200_other": {"avatar_color": "#7B68AE"},
            "mig0200_none": {"calendar_week_start": "sunday"},
            "mig0200_number": {"avatar_color": 7},
            "mig0200_null": {"avatar_color": None},
        }
    finally:
        _alembic("upgrade", "head")
        await _execute("DELETE FROM users WHERE login LIKE 'mig0200_%'")
        await _set_palette(saved)


@pytest.mark.parametrize("value", ["not json", '{"a": "#5B8C5A"}', '"#5B8C5A"', "[]", '["#c49a3c","#7B68AE"]'])
async def test_a_palette_that_is_not_a_list_of_old_colours_is_left_alone(value: str) -> None:
    revision, down = _revisions()
    saved = await _palette()
    try:
        _alembic("downgrade", down)
        await _set_palette(value)
        _alembic("upgrade", revision)
        assert await _palette() == value
    finally:
        _alembic("upgrade", "head")
        await _set_palette(saved)
