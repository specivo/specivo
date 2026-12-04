"""Migration 0123 records the person each agent saved a recurring pattern for.

Seeded at 0122: three patterns of one project. ``agent`` works for
``person``, ``loner`` works for nobody.

- ``by_agent``: authored and last saved by ``agent``;
- ``by_person``: authored by ``person``, last saved by ``agent``;
- ``by_loner``: authored by ``loner``, never saved since (no last writer).

The upgrade adds ``author_person_id`` and ``last_writer_person_id`` (nullable,
``ON DELETE SET NULL``, partial indexes) and backfills them from the current
``works_for_id`` of the author and the last writer; it also lets a generator
skip record ``on_behalf_of_reassigned`` (with no permission). The downgrade
keeps such skips as skips without a reason, restores the 0121 constraint and
drops the columns; a second upgrade backfills again.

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
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0123_recurring_pattern_person_snapshot.py"
_KEY = "MRPS"
_PERSON = "migration_0123_person"
_AGENT = "migration_0123_agent"
_LONER = "migration_0123_loner"
_TRACKER = "Migration 0123 Task"
_REASSIGNED = "on_behalf_of_reassigned"
_COLUMNS = ("author_person_id", "last_writer_person_id")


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
    # Patterns and their exceptions go with the project (ON DELETE CASCADE); agents before their person.
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    await _execute("DELETE FROM users WHERE login IN (:agent, :loner)", agent=_AGENT, loner=_LONER)
    await _execute("DELETE FROM users WHERE login = :login", login=_PERSON)
    await _execute("DELETE FROM trackers WHERE name = :name", name=_TRACKER)


async def _user(login: str, *, agent: bool, works_for: str | None = None) -> None:
    await _execute(
        "INSERT INTO users (login, email, display_name, is_service_account, works_for_id)"
        " VALUES (:login, :email, :login, :agent, (SELECT id FROM users WHERE login = :works_for))",
        login=login,
        email=f"{login}@example.com",
        agent=agent,
        works_for=works_for,
    )


async def _pattern(name: str, author: str, writer: str | None) -> None:
    await _execute(
        "INSERT INTO recurring_patterns (project_id, author_id, last_written_by_id, name, template_tracker_id,"
        " template_subject, freq, dtstart)"
        " SELECT p.id, a.id, (SELECT id FROM users WHERE login = :writer), :name, t.id, :name, 'daily',"
        " '2026-01-01T09:00:00+00:00'"
        " FROM projects p, users a, trackers t WHERE p.key = :key AND a.login = :author AND t.name = :tracker",
        name=name,
        author=author,
        writer=writer,
        key=_KEY,
        tracker=_TRACKER,
    )


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration person snapshot', 'mrps', :key, 'mrps', 1, false, false, 0)",
        key=_KEY,
    )
    await _user(_PERSON, agent=False)
    await _user(_AGENT, agent=True, works_for=_PERSON)
    await _user(_LONER, agent=True)
    await _execute("INSERT INTO trackers (name) VALUES (:name)", name=_TRACKER)
    await _pattern("by_agent", _AGENT, _AGENT)
    await _pattern("by_person", _PERSON, _AGENT)
    await _pattern("by_loner", _LONER, None)


async def _snapshots() -> dict[str, tuple[str | None, str | None]]:
    """Each pattern's recorded people, as logins."""
    rows = await _execute(
        "SELECT rp.name, a.login, w.login FROM recurring_patterns rp JOIN projects p ON p.id = rp.project_id"
        " LEFT JOIN users a ON a.id = rp.author_person_id LEFT JOIN users w ON w.id = rp.last_writer_person_id"
        " WHERE p.key = :key",
        key=_KEY,
    )
    return {row[0]: (row[1], row[2]) for row in rows}


async def _shape() -> list:
    """Per column: nullability, the foreign key's delete rule and target, and the partial index."""
    shape = []
    for column in _COLUMNS:
        shape += await _execute(
            "SELECT is_nullable FROM information_schema.columns"
            " WHERE table_name = 'recurring_patterns' AND column_name = :column",
            column=column,
        )
        shape += await _execute(
            "SELECT c.confdeltype::text, c.confrelid::regclass::text FROM pg_constraint c"
            " JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)"
            " WHERE c.conrelid = 'recurring_patterns'::regclass AND c.contype = 'f' AND a.attname = :column",
            column=column,
        )
        shape += await _execute(
            "SELECT indexdef LIKE '%WHERE (' || :column || ' IS NOT NULL)' FROM pg_indexes"
            " WHERE tablename = 'recurring_patterns' AND indexname = 'ix_recurring_patterns_' || :column",
            column=column,
        )
    return shape


async def _skip(day: int, reason: str | None, permission: str | None = None) -> None:
    await _execute(
        "INSERT INTO recurrence_exceptions (recurring_pattern_id, occurrence_at, kind, reason, missing_permission)"
        " SELECT rp.id, make_timestamptz(2026, 1, :day, 9, 0, 0, 'UTC'), 'skip', :reason, :permission"
        " FROM recurring_patterns rp JOIN projects p ON p.id = rp.project_id"
        " WHERE p.key = :key AND rp.name = 'by_agent'",
        day=day,
        reason=reason,
        permission=permission,
        key=_KEY,
    )


async def _skips() -> dict[int, tuple[str | None, str | None]]:
    rows = await _execute(
        "SELECT extract(day FROM e.occurrence_at AT TIME ZONE 'UTC')::int, e.reason, e.missing_permission"
        " FROM recurrence_exceptions e JOIN recurring_patterns rp ON rp.id = e.recurring_pattern_id"
        " JOIN projects p ON p.id = rp.project_id WHERE p.key = :key",
        key=_KEY,
    )
    return {row[0]: (row[1], row[2]) for row in rows}


async def _refused(day: int, reason: str | None, permission: str | None = None) -> None:
    with pytest.raises(IntegrityError, match="ck_recurrence_exceptions_"):
        await _skip(day, reason, permission)


_BACKFILLED = {
    "by_agent": (_PERSON, _PERSON),
    "by_person": (None, _PERSON),
    "by_loner": (None, None),
}
_PRESENT = [("YES",), ("n", "users"), (True,)] * 2


async def test_upgrade_backfills_the_people_and_downgrade_drops_them() -> None:
    revision, down = _revisions()
    await _cleanup()
    _alembic("downgrade", down)
    try:
        await _seed()
        assert await _shape() == []
        await _refused(1, _REASSIGNED)

        _alembic("upgrade", revision)
        assert await _shape() == _PRESENT
        assert await _snapshots() == _BACKFILLED
        await _skip(1, _REASSIGNED)
        await _skip(2, "on_behalf_of_not_permitted", "add_issues")
        await _refused(3, _REASSIGNED, "add_issues")
        assert await _skips() == {1: (_REASSIGNED, None), 2: ("on_behalf_of_not_permitted", "add_issues")}

        _alembic("downgrade", down)
        assert await _shape() == []
        assert await _skips() == {1: (None, None), 2: ("on_behalf_of_not_permitted", "add_issues")}
        await _refused(3, _REASSIGNED)

        _alembic("upgrade", revision)
        assert await _shape() == _PRESENT
        assert await _snapshots() == _BACKFILLED
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
