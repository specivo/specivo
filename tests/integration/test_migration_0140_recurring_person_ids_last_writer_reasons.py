"""Migration 0140: recurring patterns keep a deleted person's id; the last writer's skips get their own reasons.

Seeded at 0139: one project, ``person`` (an author), ``helper`` (the person
``agent`` works for) and ``agent``. Two patterns, both recording ``helper``
for ``agent``:

- ``by_agent``: authored and last saved by ``agent``;
- ``by_person``: authored by ``person``, last saved by ``agent``.

Each has an ``on_behalf_of_not_permitted`` (``add_issues``) and an
``on_behalf_of_reassigned`` skip.

The upgrade drops the foreign keys and partial indexes of
``author_person_id`` and ``last_writer_person_id`` (deleting ``helper`` then
keeps its id), moves the skips of ``by_person`` to ``last_writer_*`` (only the
last writer's check records those on a person's pattern) and leaves those
of ``by_agent``; the constraints take the new reasons. The downgrade moves
them back, clears the ids of deleted people and restores the foreign keys
and indexes; a second upgrade works again.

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
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0140_recurring_person_ids_last_writer_reasons.py"
_KEY = "MRLW"
_PERSON = "migration_0140_person"
_HELPER = "migration_0140_helper"
_AGENT = "migration_0140_agent"
_TRACKER = "Migration 0140 Task"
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
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    await _execute("DELETE FROM users WHERE login = :login", login=_AGENT)
    await _execute("DELETE FROM users WHERE login IN (:a, :b)", a=_PERSON, b=_HELPER)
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


async def _pattern(name: str, author: str) -> None:
    await _execute(
        "INSERT INTO recurring_patterns (project_id, author_id, last_written_by_id, author_person_id,"
        " last_writer_person_id, name, template_tracker_id, template_subject, freq, dtstart)"
        " SELECT p.id, a.id, w.id, CASE WHEN a.is_service_account THEN h.id END, h.id, :name, t.id, :name,"
        " 'daily', '2026-01-01T09:00:00+00:00'"
        " FROM projects p, users a, users w, users h, trackers t"
        " WHERE p.key = :key AND a.login = :author AND w.login = :agent AND h.login = :helper AND t.name = :tracker",
        name=name,
        author=author,
        agent=_AGENT,
        helper=_HELPER,
        key=_KEY,
        tracker=_TRACKER,
    )


async def _skip(pattern: str, day: int, reason: str | None, permission: str | None = None) -> None:
    await _execute(
        "INSERT INTO recurrence_exceptions (recurring_pattern_id, occurrence_at, kind, reason, missing_permission)"
        " SELECT rp.id, make_timestamptz(2026, 1, :day, 9, 0, 0, 'UTC'), 'skip', :reason, :permission"
        " FROM recurring_patterns rp JOIN projects p ON p.id = rp.project_id"
        " WHERE p.key = :key AND rp.name = :pattern",
        pattern=pattern,
        day=day,
        reason=reason,
        permission=permission,
        key=_KEY,
    )


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration last writer', 'mrlw', :key, 'mrlw', 1, false, false, 0)",
        key=_KEY,
    )
    await _user(_PERSON, agent=False)
    await _user(_HELPER, agent=False)
    await _user(_AGENT, agent=True, works_for=_HELPER)
    await _execute("INSERT INTO trackers (name) VALUES (:name)", name=_TRACKER)
    for name, author in (("by_agent", _AGENT), ("by_person", _PERSON)):
        await _pattern(name, author)
        await _skip(name, 1, "on_behalf_of_not_permitted", "add_issues")
        await _skip(name, 2, "on_behalf_of_reassigned")


async def _skips() -> dict[tuple[str, int], tuple[str | None, str | None]]:
    rows = await _execute(
        "SELECT rp.name, extract(day FROM e.occurrence_at AT TIME ZONE 'UTC')::int, e.reason, e.missing_permission"
        " FROM recurrence_exceptions e JOIN recurring_patterns rp ON rp.id = e.recurring_pattern_id"
        " JOIN projects p ON p.id = rp.project_id WHERE p.key = :key",
        key=_KEY,
    )
    return {(row[0], row[1]): (row[2], row[3]) for row in rows}


async def _person_ids() -> dict[str, tuple[int | None, int | None]]:
    rows = await _execute(
        "SELECT rp.name, rp.author_person_id, rp.last_writer_person_id FROM recurring_patterns rp"
        " JOIN projects p ON p.id = rp.project_id WHERE p.key = :key",
        key=_KEY,
    )
    return {row[0]: (row[1], row[2]) for row in rows}


async def _shape() -> list:
    """Per column: the foreign key's delete rule and target, and the partial index."""
    shape = []
    for column in _COLUMNS:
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


async def _helper_id() -> int:
    [(helper_id,)] = await _execute("SELECT id FROM users WHERE login = :login", login=_HELPER)
    return int(helper_id)


async def _refused(pattern: str, day: int, reason: str, permission: str | None = None) -> None:
    with pytest.raises(IntegrityError, match="ck_recurrence_exceptions_"):
        await _skip(pattern, day, reason, permission)


_BEFORE = {
    ("by_agent", 1): ("on_behalf_of_not_permitted", "add_issues"),
    ("by_agent", 2): ("on_behalf_of_reassigned", None),
    ("by_person", 1): ("on_behalf_of_not_permitted", "add_issues"),
    ("by_person", 2): ("on_behalf_of_reassigned", None),
}
_AFTER = {
    **_BEFORE,
    ("by_person", 1): ("last_writer_not_permitted", "add_issues"),
    ("by_person", 2): ("last_writer_reassigned", None),
}
_PRESENT = [("n", "users"), (True,)] * 2


async def test_upgrade_keeps_a_deleted_persons_id_and_names_the_last_writer() -> None:
    revision, down = _revisions()
    await _cleanup()
    _alembic("downgrade", down)
    try:
        await _seed()
        helper = await _helper_id()
        assert await _shape() == _PRESENT
        await _refused("by_person", 3, "last_writer_inactive")

        _alembic("upgrade", revision)
        assert await _shape() == []
        assert await _skips() == _AFTER
        await _skip("by_person", 3, "last_writer_inactive")
        await _skip("by_person", 4, "last_writer_not_permitted", "set_issues_private")
        await _refused("by_person", 5, "last_writer_reassigned", "add_issues")

        # The helper is deleted (the agent first stops working for them): both patterns keep the id.
        await _execute("UPDATE users SET works_for_id = NULL WHERE login = :login", login=_AGENT)
        await _execute("DELETE FROM users WHERE id = :id", id=helper)
        assert await _person_ids() == {"by_agent": (helper, helper), "by_person": (None, helper)}

        _alembic("downgrade", down)
        assert await _shape() == _PRESENT
        assert await _person_ids() == {"by_agent": (None, None), "by_person": (None, None)}
        assert await _skips() == {
            **_BEFORE,
            ("by_person", 3): ("on_behalf_of_inactive", None),
            ("by_person", 4): ("on_behalf_of_not_permitted", "set_issues_private"),
        }
        await _refused("by_person", 5, "last_writer_inactive")

        _alembic("upgrade", revision)
        assert await _shape() == []
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
