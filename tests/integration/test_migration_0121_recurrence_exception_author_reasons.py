"""Migration 0121 lets generator skips record that the pattern's author was refused.

Seeded at 0120: the new reasons are refused by the old constraints. After the
upgrade an ``author_inactive`` skip and an ``author_not_permitted`` skips naming
``add_issues`` or ``set_issues_private`` are stored, while an author reason on
an override, an unknown permission with ``author_not_permitted`` and a permission with
``author_inactive`` are refused; the 0120 rows still pass. The downgrade keeps
the author skips as skips without their reason and permission, restores the
old constraints, and a second upgrade works again.

Runs Alembic in a subprocess against the test database (``serial``). The
upgrade always ends at head, even when an assertion fails half-way. Rows it
inserts are committed for real and deleted at the end.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0121_recurrence_exception_author_reasons.py"
_KEY = "MRAR"
_LOGIN = "migration_0121_author"
_TRACKER = "Migration 0121 Task"
_INACTIVE = "author_inactive"
_NOT_PERMITTED = "author_not_permitted"
_PERSON_REFUSED = "on_behalf_of_not_permitted"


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
        " VALUES ('Migration author reasons', 'mrar', :key, 'mrar', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO users (login, email, display_name) VALUES (:login, 'author-0121@example.com', 'Author')",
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


async def _exception(day: int, reason: str | None, permission: str | None = None, kind: str = "skip") -> None:
    await _execute(
        "INSERT INTO recurrence_exceptions (recurring_pattern_id, occurrence_at, kind, reason, missing_permission)"
        " SELECT rp.id, make_timestamptz(2026, 1, :day, 9, 0, 0, 'UTC'), :kind, :reason, :permission"
        " FROM recurring_patterns rp JOIN projects p ON p.id = rp.project_id WHERE p.key = :key",
        day=day,
        reason=reason,
        permission=permission,
        kind=kind,
        key=_KEY,
    )


async def _rows() -> dict[int, tuple[str, str | None, str | None]]:
    rows = await _execute(
        "SELECT extract(day FROM e.occurrence_at AT TIME ZONE 'UTC')::int, e.kind, e.reason, e.missing_permission"
        " FROM recurrence_exceptions e JOIN recurring_patterns rp ON rp.id = e.recurring_pattern_id"
        " JOIN projects p ON p.id = rp.project_id WHERE p.key = :key",
        key=_KEY,
    )
    return {row[0]: (row[1], row[2], row[3]) for row in rows}


async def _refused(day: int, reason: str | None, permission: str | None = None, kind: str = "skip") -> None:
    with pytest.raises(IntegrityError, match="ck_recurrence_exceptions_"):
        await _exception(day, reason, permission, kind)


async def test_upgrade_allows_the_author_reasons_and_downgrade_clears_them() -> None:
    revision, down = _revisions()
    await _cleanup()
    _alembic("downgrade", down)
    try:
        await _seed()
        await _exception(1, _PERSON_REFUSED, "set_issues_private")
        await _refused(2, _INACTIVE)
        await _refused(2, _NOT_PERMITTED, "add_issues")

        _alembic("upgrade", revision)
        await _exception(2, _INACTIVE)
        await _exception(3, _NOT_PERMITTED, "add_issues")
        await _exception(4, _NOT_PERMITTED)
        await _exception(5, _PERSON_REFUSED, "add_issues")
        await _exception(7, _NOT_PERMITTED, "set_issues_private")
        await _refused(6, _INACTIVE, kind="override")
        await _refused(6, _NOT_PERMITTED, "admin")
        await _refused(6, _INACTIVE, "add_issues")
        await _refused(6, None, "add_issues")
        assert await _rows() == {
            1: ("skip", _PERSON_REFUSED, "set_issues_private"),
            2: ("skip", _INACTIVE, None),
            3: ("skip", _NOT_PERMITTED, "add_issues"),
            4: ("skip", _NOT_PERMITTED, None),
            5: ("skip", _PERSON_REFUSED, "add_issues"),
            7: ("skip", _NOT_PERMITTED, "set_issues_private"),
        }

        _alembic("downgrade", down)
        assert await _rows() == {
            1: ("skip", _PERSON_REFUSED, "set_issues_private"),
            2: ("skip", None, None),
            3: ("skip", None, None),
            4: ("skip", None, None),
            5: ("skip", _PERSON_REFUSED, "add_issues"),
            7: ("skip", None, None),
        }
        await _refused(6, _INACTIVE)

        _alembic("upgrade", revision)
        await _exception(6, _INACTIVE)
        assert (await _rows())[6] == ("skip", _INACTIVE, None)
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
