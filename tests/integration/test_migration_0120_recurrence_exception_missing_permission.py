"""Migration 0120 adds ``recurrence_exceptions.missing_permission``, its check constraint and a backfill.

Seeded at 0119 with a saved skip, an inactive skip and two refused skips, one
last written before the privacy check was added (so it lacked ``add_issues``)
and one after it (cause unknown). After the upgrade only the older refused
skip names ``add_issues``; a permission on another reason and an unknown
permission are refused. The downgrade drops the column (the reasons stay),
and a second upgrade adds it back with the same backfill.

Runs Alembic in a subprocess against the test database (``serial``). The
upgrade always ends at head, even when an assertion fails half-way. Rows it
inserts are committed for real and deleted at the end.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0120_recurrence_exception_missing_permission.py"
_KEY = "MREP"
_LOGIN = "migration_0120_author"
_TRACKER = "Migration 0120 Task"
_BEFORE = datetime(2026, 12, 4, 17, 0, tzinfo=UTC)
_AFTER = datetime(2026, 12, 4, 18, 0, tzinfo=UTC)
_REFUSED = "on_behalf_of_not_permitted"
_INACTIVE = "on_behalf_of_inactive"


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


async def _execute(sql: str, **params: object) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _cleanup() -> None:
    # Patterns and their exceptions go with the project (ON DELETE CASCADE).
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    await _execute("DELETE FROM users WHERE login = :login", login=_LOGIN)
    await _execute("DELETE FROM trackers WHERE name = :name", name=_TRACKER)


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration missing permission', 'mrep', :key, 'mrep', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO users (login, email, display_name) VALUES (:login, 'author-0120@example.com', 'Author')",
        login=_LOGIN,
    )
    await _execute("INSERT INTO trackers (name) VALUES (:name)", name=_TRACKER)
    await _execute(
        "INSERT INTO recurring_patterns (project_id, author_id, name, template_tracker_id, template_subject, freq,"
        " dtstart) SELECT p.id, u.id, 'Daily', t.id, 'Daily', 'daily', '2026-01-01T09:00:00+00:00'"
        " FROM projects p, users u, trackers t WHERE p.key = :key AND u.login = :login AND t.name = :tracker",
        key=_KEY,
        login=_LOGIN,
        tracker=_TRACKER,
    )
    for day, reason, written in (
        (1, None, _BEFORE),
        (2, _INACTIVE, _BEFORE),
        (3, _REFUSED, _BEFORE),
        (4, _REFUSED, _AFTER),
    ):
        await _exception(day, reason, written)


async def _exception(day: int, reason: str | None, written: datetime, permission: str | None = None) -> None:
    columns, values = "", ""
    if permission is not None:
        columns, values = ", missing_permission", ", :permission"
    await _execute(
        f"INSERT INTO recurrence_exceptions (recurring_pattern_id, occurrence_at, kind, reason, updated_at{columns})"
        " SELECT rp.id, make_timestamptz(2026, 1, :day, 9, 0, 0, 'UTC'), 'skip', :reason,"
        f" :written{values}"
        " FROM recurring_patterns rp JOIN projects p ON p.id = rp.project_id WHERE p.key = :key",
        day=day,
        reason=reason,
        written=written,
        permission=permission,
        key=_KEY,
    )


async def _rows(column: str) -> dict[int, tuple[str | None, str | None]]:
    rows = await _execute(
        f"SELECT extract(day FROM e.occurrence_at AT TIME ZONE 'UTC')::int, e.reason, {column}"
        " FROM recurrence_exceptions e JOIN recurring_patterns rp ON rp.id = e.recurring_pattern_id"
        " JOIN projects p ON p.id = rp.project_id WHERE p.key = :key",
        key=_KEY,
    )
    return {row[0]: (row[1], row[2]) for row in rows}


async def _has_column() -> bool:
    rows = await _execute(
        "SELECT 1 FROM information_schema.columns"
        " WHERE table_name = 'recurrence_exceptions' AND column_name = 'missing_permission'"
    )
    return bool(rows)


_BACKFILLED = {
    1: (None, None),
    2: (_INACTIVE, None),
    3: (_REFUSED, "add_issues"),
    4: (_REFUSED, None),
}


async def test_upgrade_backfills_old_refusals_and_downgrade_drops_the_column() -> None:
    revision, down = _revisions()
    await _cleanup()
    _alembic("downgrade", down)
    try:
        assert not await _has_column()
        await _seed()

        _alembic("upgrade", revision)
        assert await _rows("e.missing_permission") == _BACKFILLED
        await _exception(5, _REFUSED, _AFTER, "set_issues_private")
        for day, reason, permission in ((6, _INACTIVE, "add_issues"), (7, None, "add_issues"), (8, _REFUSED, "admin")):
            with pytest.raises(IntegrityError, match="ck_recurrence_exceptions_missing_permission"):
                await _exception(day, reason, _AFTER, permission)

        _alembic("downgrade", down)
        assert not await _has_column()
        assert (await _rows("NULL"))[5] == (_REFUSED, None)

        _alembic("upgrade", revision)
        assert await _rows("e.missing_permission") == {**_BACKFILLED, 5: (_REFUSED, None)}
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
