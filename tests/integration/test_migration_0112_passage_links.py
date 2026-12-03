"""Migration 0112 adds ``passage_links``.

Seeded at 0111 with a meeting, two passages and an issue. After the upgrade
nothing else has changed and a link can be stored, with its checks: one
target, a span never with a range, one link per passage, type and target.
Deleting a passage deletes its links. The downgrade drops the table and keeps
the passages; upgrading again gives an empty, working table.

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
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0112_passage_links.py"
_KEY = "MPL"
_MEETING = "(SELECT m.id FROM meetings m JOIN projects p ON p.id = m.project_id WHERE p.key = :key)"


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
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"DELETE FROM {table} WHERE name = 'MPL lookup'")
    await _execute("DELETE FROM users WHERE login = 'mpl_author'")


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration passage links', 'mpl', :key, 'mpl', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO meetings (project_id, number, title, starts_at, status, transcript_status, lock_version,"
        " passage_sequence) SELECT id, 1, 'Roadmap sync', now(), 'held', 'imported', 1, 2 FROM projects"
        " WHERE key = :key",
        key=_KEY,
    )
    for number in (1, 2):
        await _execute(
            "INSERT INTO passages (meeting_id, project_id, number, position, text, lock_version)"
            f" SELECT m.id, m.project_id, {number}, {number}, 'Close MPL-1 first.', 1 FROM meetings m"
            f" WHERE m.id = {_MEETING}",
            key=_KEY,
        )
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"INSERT INTO {table} (name) VALUES ('MPL lookup')")
    await _execute(
        "INSERT INTO users (login, email, display_name) VALUES ('mpl_author', 'mpl@example.test', 'MPL author')"
    )
    lookup = "(SELECT id FROM {table} WHERE name = 'MPL lookup')"
    await _execute(
        "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id,"
        " author_id, subject, lock_version)"
        f" SELECT p.id, p.key, 1, {lookup.format(table='trackers')}, {lookup.format(table='issue_statuses')},"
        f" {lookup.format(table='issue_priorities')}, (SELECT id FROM users WHERE login = 'mpl_author'),"
        " 'Roadmap', 1 FROM projects p WHERE p.key = :key",
        key=_KEY,
    )


_PASSAGE = "(SELECT id FROM passages WHERE meeting_id = " + _MEETING + " AND number = {n})"
_ISSUE = "(SELECT i.id FROM issues i JOIN projects p ON p.id = i.project_id WHERE p.key = :key)"


async def _insert_link(**columns: object) -> None:
    values = {
        "meeting_id": _MEETING,
        "passage_id": _PASSAGE.format(n=1),
        "link_type": "'discussed'",
        "target_issue_id": _ISSUE,
        "origin": "'person'",
        **{k: str(v) for k, v in columns.items()},
    }
    names = ", ".join(values)
    await _execute(f"INSERT INTO passage_links ({names}) VALUES ({', '.join(values.values())})", key=_KEY)


async def _has_table() -> bool:
    rows = await _execute("SELECT 1 FROM information_schema.tables WHERE table_name = 'passage_links'")
    return bool(rows)


async def _links() -> int:
    rows = await _execute(f"SELECT count(*) FROM passage_links WHERE meeting_id = {_MEETING}", key=_KEY)
    return int(rows[0][0])


async def test_upgrade_adds_passage_links_with_their_checks_and_the_downgrade_drops_them() -> None:
    revision, down = _revisions()
    await _cleanup()
    try:
        _alembic("downgrade", down)
        assert not await _has_table()
        await _seed()

        _alembic("upgrade", revision)
        assert await _has_table()
        assert await _links() == 0
        await _insert_link(span_start=6, span_end=11)
        for bad in (
            {"span_start": 6, "span_end": 11},  # the same passage, type and target
            {"link_type": "'other'"},
            {"target_issue_id": "NULL"},
            {"span_start": 4},
            {"span_start": 5, "span_end": 3},
            {"link_type": "'action_for'", "end_passage_id": _PASSAGE.format(n=2), "span_start": 0, "span_end": 3},
            {"link_type": "'action_for'", "end_passage_id": _PASSAGE.format(n=1)},
            {"link_type": "'action_for'", "origin": "'nobody'"},
        ):
            with pytest.raises(IntegrityError):
                await _insert_link(**bad)
        await _insert_link(link_type="'action_for'", end_passage_id=_PASSAGE.format(n=2))
        assert await _links() == 2
        await _execute(f"DELETE FROM passages WHERE id = {_PASSAGE.format(n=2)}", key=_KEY)
        assert await _links() == 1

        _alembic("downgrade", down)
        assert not await _has_table()
        rows = await _execute(f"SELECT count(*) FROM passages WHERE meeting_id = {_MEETING}", key=_KEY)
        assert rows[0][0] == 1

        _alembic("upgrade", revision)
        assert await _links() == 0
        await _insert_link()
        assert await _links() == 1
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
