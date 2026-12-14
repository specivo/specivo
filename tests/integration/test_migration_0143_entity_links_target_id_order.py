"""Migration 0143: text links are indexed by (target, id) instead of by target alone.

A link seeded at 0142 keeps its row through the upgrade and the downgrade,
and is found through the new index; the downgrade restores the single-column
indexes. Runs Alembic in a subprocess against the test database, so it
changes schema shared by every test and is marked ``serial``. The upgrade
always ends at head, even when an assertion fails half-way. Rows it inserts
are committed for real and deleted at the end.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_OLD = {"ix_entity_links_target_issue_id", "ix_entity_links_target_wiki_page_id"}
_NEW = {"ix_entity_links_target_issue_id_id", "ix_entity_links_target_wiki_page_id_id"}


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


_KEY = "MTGX"
_NAME = "M143"


async def _execute(sql: str, **params: object) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


async def _one(sql: str, **params: object) -> int:
    [(value,)] = await _execute(sql, **params)
    return int(value)


async def _indexes() -> dict[str, str]:
    rows = await _execute("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'entity_links'")
    return {name: definition for name, definition in rows}


async def _cleanup() -> None:
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    await _execute("DELETE FROM users WHERE login = 'm143_person'")
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"DELETE FROM {table} WHERE name = :name", name=_NAME)


async def _seed() -> tuple[int, int]:
    """Two issues, the first mentioning the second: ``(link id, target issue id)``."""
    person = await _one(
        "INSERT INTO users (login, email, display_name) VALUES ('m143_person', 'm143p@example.com', 'P') RETURNING id"
    )
    status = await _one("INSERT INTO issue_statuses (name) VALUES (:n) RETURNING id", n=_NAME)
    tracker = await _one("INSERT INTO trackers (name) VALUES (:n) RETURNING id", n=_NAME)
    priority = await _one("INSERT INTO issue_priorities (name) VALUES (:n) RETURNING id", n=_NAME)
    project = await _one(
        "INSERT INTO projects (name, identifier, key, path) VALUES ('M143', 'm143', :key, 'x') RETURNING id", key=_KEY
    )
    issues = [
        await _one(
            "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id,"
            " author_id, subject, lock_version) VALUES (:p, :key, :n, :t, :s, :pr, :u, 'M143 issue', 0) RETURNING id",
            p=project,
            key=_KEY,
            n=number,
            t=tracker,
            s=status,
            pr=priority,
            u=person,
        )
        for number in (1, 2)
    ]
    link = await _one(
        "INSERT INTO entity_links (source_type, source_issue_id, source_project_id, kind, target_type,"
        " target_issue_id, target_project_id, target_ref, origin)"
        " VALUES ('issue', :source, :p, 'mention', 'issue', :target, :p, :ref, 'text') RETURNING id",
        source=issues[0],
        target=issues[1],
        p=project,
        ref=f"{_KEY}-2",
    )
    return link, issues[1]


async def _links_into(target: int) -> list[int]:
    rows = await _execute("SELECT id FROM entity_links WHERE target_issue_id = :t ORDER BY id", t=target)
    return [row[0] for row in rows]


async def test_target_indexes_carry_the_id_and_come_back_on_downgrade() -> None:
    await _cleanup()
    _alembic("downgrade", "0142")
    try:
        before = await _indexes()
        assert _OLD <= before.keys()
        assert not _NEW & before.keys()
        link, target = await _seed()

        _alembic("upgrade", "0143")
        after = await _indexes()
        assert _NEW <= after.keys()
        assert not _OLD & after.keys()
        assert "(target_issue_id, id)" in after["ix_entity_links_target_issue_id_id"]
        assert "(target_wiki_page_id, id)" in after["ix_entity_links_target_wiki_page_id_id"]
        assert await _links_into(target) == [link]

        _alembic("downgrade", "0142")
        assert _OLD <= (await _indexes()).keys()
        assert await _links_into(target) == [link]
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
