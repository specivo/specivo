"""Migration 0131 adds ``knowledge_finding_dismissals`` and its downgrade drops it.

Seeded at 0130 with a project, a user and a wiki page. After the upgrade a dismissal of the page
can be stored once per rule, a row with two subjects or none is refused, and deleting the page
deletes its dismissal. The downgrade drops the table.

Runs Alembic in a subprocess against the test database, so it changes schema shared by every test and
is marked ``serial``. The upgrade always ends at head, even when an assertion fails half-way. Rows it
inserts are committed for real and deleted at the end.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_KEY = "MKH"
_LOGIN = "mig0131_author"
_TABLE = "knowledge_finding_dismissals"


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


async def _has_table() -> bool:
    return bool(await _execute("SELECT 1 FROM information_schema.tables WHERE table_name = :t", t=_TABLE))


async def _cleanup() -> None:
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    await _execute("DELETE FROM users WHERE login = :login", login=_LOGIN)


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration MKH', 'mkh', :key, 'mkh', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO users (login, email, display_name, status, is_admin)"
        " VALUES (:login, 'mkh@example.com', 'Author', 'active', false)",
        login=_LOGIN,
    )
    await _execute("INSERT INTO wikis (project_id) SELECT id FROM projects WHERE key = :key", key=_KEY)
    await _execute(
        "INSERT INTO wiki_pages (wiki_id, title, slug, lock_version) SELECT w.id, 'Lonely', 'lonely', 1"
        " FROM wikis w JOIN projects p ON p.id = w.project_id WHERE p.key = :key",
        key=_KEY,
    )


_INSERT = (
    "INSERT INTO knowledge_finding_dismissals (project_id, rule, subject_wiki_page_id, subject_issue_id,"
    " fingerprint, dismissed_by_id) SELECT p.id, :rule, wp.id, CAST(:issue AS integer), repeat('a', 64), u.id"
    " FROM projects p JOIN wikis w ON w.project_id = p.id JOIN wiki_pages wp ON wp.wiki_id = w.id, users u"
    " WHERE p.key = 'MKH' AND u.login = 'mig0131_author'"
)


async def test_upgrade_creates_the_table_and_downgrade_drops_it() -> None:
    await _cleanup()
    try:
        _alembic("downgrade", "0130")
        assert not await _has_table()
        await _seed()

        _alembic("upgrade", "0131")
        assert await _has_table()
        await _execute(_INSERT, rule="orphan_page", issue=None)
        await _execute(_INSERT, rule="broken_link", issue=None)
        with pytest.raises(IntegrityError):
            await _execute(_INSERT, rule="orphan_page", issue=None)
        with pytest.raises(IntegrityError, match="ck_knowledge_finding_dismissals_one_subject"):
            await _execute(
                "INSERT INTO knowledge_finding_dismissals (project_id, rule, fingerprint)"
                " SELECT id, 'orphan_page', repeat('a', 64) FROM projects WHERE key = 'MKH'"
            )
        assert len(await _execute(f"SELECT id FROM {_TABLE} WHERE rule IN ('orphan_page', 'broken_link')")) >= 2
        await _execute("DELETE FROM users WHERE login = :login", login=_LOGIN)
        kept = await _execute(
            f"SELECT d.dismissed_by_id FROM {_TABLE} d JOIN projects p ON p.id = d.project_id WHERE p.key = :key",
            key=_KEY,
        )
        assert kept == [(None,), (None,)]
        await _execute(
            "DELETE FROM wiki_pages WHERE slug = 'lonely' AND wiki_id IN"
            " (SELECT w.id FROM wikis w JOIN projects p ON p.id = w.project_id WHERE p.key = :key)",
            key=_KEY,
        )
        left = await _execute(
            f"SELECT count(*) FROM {_TABLE} d JOIN projects p ON p.id = d.project_id WHERE p.key = :key", key=_KEY
        )
        assert left == [(0,)]

        _alembic("downgrade", "0130")
        assert not await _has_table()
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
