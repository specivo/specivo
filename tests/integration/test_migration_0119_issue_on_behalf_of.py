"""Migration 0119 adds ``issues.on_behalf_of_id`` and fills it from each issue's creation journal.

Seeded at 0118 with the shapes real data holds, by an agent account and the
person it works for:

- ``created``: the agent's issue with a creation journal (the description
  baseline, written in the creating transaction) naming the person: filled;
- ``later``: the agent's issue without a creation journal, edited later by
  the agent for the person: stays NULL (the edit is not the creation);
- ``own_key``: the person's issue through their own key (the journal names
  the person, who is also the author): stays NULL;
- ``autonomous``: the agent's issue with a creation journal naming nobody:
  stays NULL;
- ``other_first``: an issue whose first journal is somebody else's, naming
  the person, at the creation time: stays NULL.

The downgrade drops the column; a second upgrade fills it the same way. A
deleted person clears the value (``ON DELETE SET NULL``).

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
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_MIGRATION = _REPO_ROOT / "alembic" / "versions" / "0119_issue_on_behalf_of.py"
_KEY = "MIOB"
_PREFIX = "migration_0119_"
_LOOKUP = "Migration 0119"
_CREATED = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
_EDITED = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)

#: Issue subject: (author, [(journal author, on behalf of, created at)]) in sequence order.
_ISSUES: dict[str, tuple[str, list[tuple[str, str | None, datetime]]]] = {
    "created": ("agent", [("agent", "person", _CREATED), ("agent", "person", _EDITED)]),
    "later": ("agent", [("agent", "person", _EDITED)]),
    "own_key": ("person", [("person", "person", _CREATED)]),
    "autonomous": ("agent", [("agent", None, _CREATED)]),
    "other_first": ("agent", [("other", "person", _CREATED)]),
}
_FILLED = {"created": "person"}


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
    # Issues and their journals go with the project (ON DELETE CASCADE).
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    await _execute("DELETE FROM users WHERE login LIKE :prefix", prefix=f"{_PREFIX}%")
    await _execute("DELETE FROM trackers WHERE name = :name", name=_LOOKUP)
    await _execute("DELETE FROM issue_statuses WHERE name = :name", name=_LOOKUP)
    await _execute("DELETE FROM issue_priorities WHERE name = :name", name=_LOOKUP)


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration issue on behalf', 'miob', :key, 'miob', 1, false, false, 0)",
        key=_KEY,
    )
    for name in ("agent", "person", "other"):
        await _execute(
            "INSERT INTO users (login, email, display_name) VALUES (:login, :email, :name)",
            login=f"{_PREFIX}{name}",
            email=f"{name}-0119@example.com",
            name=name.title(),
        )
    await _execute("INSERT INTO trackers (name) VALUES (:name)", name=_LOOKUP)
    await _execute("INSERT INTO issue_statuses (name) VALUES (:name)", name=_LOOKUP)
    await _execute("INSERT INTO issue_priorities (name) VALUES (:name)", name=_LOOKUP)
    for number, (subject, (author, journals)) in enumerate(_ISSUES.items(), start=1):
        await _execute(
            "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id,"
            " author_id, subject, lock_version, created_at)"
            " SELECT p.id, p.key, :number, t.id, s.id, pr.id, u.id, :subject, 0, :created"
            " FROM projects p, trackers t, issue_statuses s, issue_priorities pr, users u"
            " WHERE p.key = :key AND t.name = :lookup AND s.name = :lookup AND pr.name = :lookup AND u.login = :login",
            number=number,
            subject=subject,
            created=_CREATED,
            key=_KEY,
            lookup=_LOOKUP,
            login=f"{_PREFIX}{author}",
        )
        for sequence, (writer, on_behalf, at) in enumerate(journals, start=1):
            await _execute(
                "INSERT INTO journals (issue_id, project_id, user_id, on_behalf_of_id, sequence, created_at)"
                " SELECT i.id, i.project_id, w.id, (SELECT id FROM users WHERE login = :on_behalf), :sequence, :at"
                " FROM issues i, users w WHERE i.project_key = :key AND i.subject = :subject AND w.login = :writer",
                on_behalf=f"{_PREFIX}{on_behalf}" if on_behalf else None,
                sequence=sequence,
                at=at,
                key=_KEY,
                subject=subject,
                writer=f"{_PREFIX}{writer}",
            )


async def _people_acted_for() -> dict[str, str | None]:
    rows = await _execute(
        "SELECT i.subject, u.login FROM issues i LEFT JOIN users u ON u.id = i.on_behalf_of_id"
        " WHERE i.project_key = :key",
        key=_KEY,
    )
    return {subject: None if login is None else login.removeprefix(_PREFIX) for subject, login in rows}


async def _has_column() -> bool:
    rows = await _execute(
        "SELECT 1 FROM information_schema.columns WHERE table_name = 'issues' AND column_name = 'on_behalf_of_id'"
    )
    return bool(rows)


async def test_upgrade_fills_the_person_from_the_creation_journal_and_downgrade_drops_it() -> None:
    revision, down = _revisions()
    expected = {subject: _FILLED.get(subject) for subject in _ISSUES}
    await _cleanup()
    _alembic("downgrade", down)
    try:
        assert not await _has_column()
        await _seed()

        _alembic("upgrade", revision)
        assert await _people_acted_for() == expected

        _alembic("downgrade", down)
        assert not await _has_column()

        _alembic("upgrade", revision)
        assert await _people_acted_for() == expected

        # Deleting the person clears the value (their journals first: journals.user_id is RESTRICT).
        await _execute(
            "DELETE FROM journals WHERE user_id = (SELECT id FROM users WHERE login = :login)",
            login=f"{_PREFIX}person",
        )
        await _execute("DELETE FROM issues WHERE project_key = :key AND subject = 'own_key'", key=_KEY)
        await _execute("DELETE FROM users WHERE login = :login", login=f"{_PREFIX}person")
        assert (await _people_acted_for())["created"] is None
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
