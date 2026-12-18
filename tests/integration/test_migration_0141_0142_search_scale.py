"""Migrations 0141 and 0142: chunks carry their project and source type; wiki versions mark the current one.

Seeded at 0140: one project with a search source of each of two types and
their chunks, and a wiki page with three versions (and one with one).

- 0141 copies ``project_id`` and ``source_type`` from each chunk's source
  (NOT NULL), keeps the full-text GIN index and adds the
  ``(source_type, project_id, id)`` index; a chunk inserted afterwards gets
  both from its source through the trigger. Downgrade drops the columns and
  the index and leaves the trigger working without them.
- 0142 marks the highest version of each page current and nothing else,
  swaps the GIN index over every version for a partial one, and from then on
  a new version takes the mark. Downgrade drops the column, its indexes and
  triggers, and brings the full GIN index back.

Runs Alembic in a subprocess against the test database (``serial``). The
upgrade always ends at head, even when an assertion fails half-way. Rows it
inserts are committed for real and deleted at the end.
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
_KEY = "MSSC"
_LOGIN = "migration_0141_author"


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
    await _execute("DELETE FROM users WHERE login = :login", login=_LOGIN)


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration search scale', 'mssc', :key, 'mssc', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO users (login, email, display_name) VALUES (:login, :email, :login)",
        login=_LOGIN,
        email=f"{_LOGIN}@example.com",
    )
    for source_type, entity_id, chunks in (("journal", 9_100_001, 2), ("attachment", 9_100_002, 1)):
        await _execute(
            "INSERT INTO search_sources (source_type, entity_id, project_id)"
            " SELECT :type, :entity, id FROM projects WHERE key = :key",
            type=source_type,
            entity=entity_id,
            key=_KEY,
        )
        for index in range(chunks):
            await _execute(
                "INSERT INTO search_chunks (source_id, chunk_index, content)"
                " SELECT id, CAST(:index AS integer), 'Kiwifruit vault ' || CAST(:index AS integer) FROM search_sources"
                " WHERE source_type = :type AND entity_id = :entity",
                index=index,
                type=source_type,
                entity=entity_id,
            )
    await _execute("INSERT INTO wikis (project_id) SELECT id FROM projects WHERE key = :key", key=_KEY)
    for slug, versions in (("three", 3), ("one", 1)):
        await _execute(
            "INSERT INTO wiki_pages (wiki_id, title, slug) SELECT w.id, :slug, :slug"
            " FROM wikis w JOIN projects p ON p.id = w.project_id WHERE p.key = :key",
            slug=slug,
            key=_KEY,
        )
        # Inserted newest first, as an import might: the mark goes by version number, not row order.
        for version in range(versions, 0, -1):
            await _version(slug, version)


async def _version(slug: str, version: int) -> None:
    await _execute(
        "INSERT INTO wiki_contents (page_id, author_id, text, version)"
        " SELECT wp.id, u.id, 'Version ' || CAST(:version AS integer), CAST(:version AS integer) FROM wiki_pages wp"
        " JOIN wikis w ON w.id = wp.wiki_id JOIN projects p ON p.id = w.project_id, users u"
        " WHERE p.key = :key AND wp.slug = :slug AND u.login = :login",
        version=version,
        key=_KEY,
        slug=slug,
        login=_LOGIN,
    )


async def _chunks() -> list[tuple[str, int, bool]]:
    """Per chunk: its source's type, its index, and whether its copies match the source."""
    rows = await _execute(
        "SELECT ss.source_type, sc.chunk_index,"
        " sc.project_id = ss.project_id AND sc.source_type = ss.source_type"
        " FROM search_chunks sc JOIN search_sources ss ON ss.id = sc.source_id"
        " JOIN projects p ON p.id = ss.project_id WHERE p.key = :key ORDER BY 1, 2",
        key=_KEY,
    )
    return [(row[0], row[1], row[2]) for row in rows]


async def _current() -> list[tuple[str, int, bool]]:
    rows = await _execute(
        "SELECT wp.slug, wc.version, wc.is_current FROM wiki_contents wc"
        " JOIN wiki_pages wp ON wp.id = wc.page_id JOIN wikis w ON w.id = wp.wiki_id"
        " JOIN projects p ON p.id = w.project_id WHERE p.key = :key ORDER BY 1, 2",
        key=_KEY,
    )
    return [(row[0], row[1], row[2]) for row in rows]


async def _columns(table: str, *names: str) -> list[tuple[str, str]]:
    rows = await _execute(
        "SELECT column_name, is_nullable FROM information_schema.columns"
        " WHERE table_name = :table AND column_name = ANY(:names) ORDER BY 1",
        table=table,
        names=list(names),
    )
    return [(row[0], row[1]) for row in rows]


async def _indexes(table: str) -> set[str]:
    rows = await _execute("SELECT indexname FROM pg_indexes WHERE tablename = :table", table=table)
    return {row[0] for row in rows}


async def test_chunks_get_their_project_and_wiki_versions_their_current_mark() -> None:
    await _cleanup()
    _alembic("downgrade", "0140")
    try:
        await _seed()
        assert await _columns("search_chunks", "project_id", "source_type") == []

        _alembic("upgrade", "0141")
        assert await _columns("search_chunks", "project_id", "source_type") == [
            ("project_id", "NO"),
            ("source_type", "NO"),
        ]
        assert await _chunks() == [("attachment", 0, True), ("journal", 0, True), ("journal", 1, True)]
        assert {"ix_search_chunks_fts", "ix_search_chunks_type_project_id"} <= await _indexes("search_chunks")
        # A chunk written after the upgrade gets both from its source, whatever it is given.
        await _execute(
            "INSERT INTO search_chunks (source_id, chunk_index, content, project_id, source_type)"
            " SELECT id, 2, 'Kiwifruit vault 2', 0, 'issue' FROM search_sources"
            " WHERE source_type = 'journal' AND entity_id = 9100001"
        )
        assert ("journal", 2, True) in await _chunks()

        _alembic("upgrade", "0142")
        assert await _current() == [
            ("one", 1, True),
            ("three", 1, False),
            ("three", 2, False),
            ("three", 3, True),
        ]
        indexes = await _indexes("wiki_contents")
        assert {"ix_wiki_contents_search_gin_current", "uq_wiki_contents_current_page"} <= indexes
        assert "ix_wiki_contents_search_gin" not in indexes
        await _version("three", 4)
        assert [row for row in await _current() if row[0] == "three"] == [
            ("three", 1, False),
            ("three", 2, False),
            ("three", 3, False),
            ("three", 4, True),
        ]

        _alembic("downgrade", "0140")
        assert await _columns("wiki_contents", "is_current") == []
        assert await _columns("search_chunks", "project_id", "source_type") == []
        assert "ix_wiki_contents_search_gin" in await _indexes("wiki_contents")
        assert "ix_search_chunks_type_project_id" not in await _indexes("search_chunks")
        # Writes still work at 0140: a version and a chunk.
        await _version("three", 5)
        await _execute(
            "INSERT INTO search_chunks (source_id, chunk_index, content)"
            " SELECT id, 3, 'Kiwifruit vault 3' FROM search_sources"
            " WHERE source_type = 'journal' AND entity_id = 9100001"
        )

        _alembic("upgrade", "0142")
        assert [row for row in await _current() if row[0] == "three"][-1] == ("three", 5, True)
        assert all(matches for _type, _index, matches in await _chunks())
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
