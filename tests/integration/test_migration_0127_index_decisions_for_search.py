"""Migration 0127 indexes the decisions recorded before decisions were searchable; its downgrade removes them.

A decision inserted at 0126 (as one recorded before the upgrade: no search
row) gets a source and one chunk with its title, statement and rationale,
whose full-text vector the trigger fills. The downgrade removes every
decision source.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at
head. Rows it inserts are committed for real and deleted at the end.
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
_KEY = "MGX"
_LOGIN = "mig0127_author"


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
    await _execute(
        "DELETE FROM search_sources WHERE source_type = 'decision'"
        " AND project_id IN (SELECT id FROM projects WHERE key = :key)",
        key=_KEY,
    )
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    await _execute("DELETE FROM users WHERE login = :login", login=_LOGIN)


async def _chunks() -> list:
    return await _execute(
        "SELECT d.number, sc.chunk_index, sc.content, sc.search_vector IS NOT NULL"
        " FROM decisions d JOIN projects p ON p.id = d.project_id"
        " JOIN search_sources ss ON ss.source_type = 'decision' AND ss.entity_id = d.id"
        " JOIN search_chunks sc ON sc.source_id = ss.id"
        " WHERE p.key = :key ORDER BY d.number",
        key=_KEY,
    )


async def test_upgrade_indexes_existing_decisions_and_downgrade_removes_them() -> None:
    await _cleanup()
    try:
        _alembic("downgrade", "0126")
        await _execute(
            "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
            " VALUES ('Migration MGX', 'mgx', :key, 'mgx', 1, false, false, 0)",
            key=_KEY,
        )
        await _execute(
            "INSERT INTO users (login, email, display_name, status, is_admin)"
            " VALUES (:login, 'mgx-author@example.com', 'Author', 'active', false)",
            login=_LOGIN,
        )
        for number, rationale in ((1, "It is what we run."), (2, None)):
            await _execute(
                "INSERT INTO decisions (project_id, number, title, statement, rationale, author_id, origin,"
                " lock_version) SELECT p.id, :number, 'Use PostgreSQL', 'One server.', :rationale, u.id, 'person', 1"
                " FROM projects p, users u WHERE p.key = :key AND u.login = :login",
                number=number,
                rationale=rationale,
                key=_KEY,
                login=_LOGIN,
            )
        assert await _chunks() == []

        _alembic("upgrade", "0127")
        assert await _chunks() == [
            (1, 0, "Use PostgreSQL\n\nOne server.\n\nIt is what we run.", True),
            (2, 0, "Use PostgreSQL\n\nOne server.", True),
        ]

        _alembic("downgrade", "0126")
        assert await _chunks() == []
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
