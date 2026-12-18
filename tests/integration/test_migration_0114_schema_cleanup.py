"""Migration 0114: BIGINT keys, redundant indexes dropped, bare foreign keys indexed; and its downgrade.

On a database holding journals, details, reactions, search chunks and
embeddings (committed, so Alembic's own connection sees them): the upgrade
widens the columns and sequences and swaps the indexes, the downgrade puts back
``integer`` and the old indexes, and a second upgrade gives the 0114 shape
again, with every row and id kept throughout. The checks compare definitions:
every index definition and column type after the round trip equals the one
before it, and at 0113 the schema guard's redundancy check finds exactly the
indexes the migration drops (each with the cover the migration names present),
besides the ones a later migration drops.

The downgrade refuses, naming the column or the sequence, when an id has gone
past the INTEGER range, and changes nothing.

The data tests start at 0114 (later revisions partition the embeddings).
Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at head
and the seeded rows are always deleted, even when an assertion fails half-way.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration.schema_guards import load_indexes, redundant_indexes

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_migration() -> ModuleType:
    path = _REPO_ROOT / "alembic" / "versions" / "0114_schema_cleanup_keys_indexes.py"
    spec = importlib.util.spec_from_file_location("migration_0114", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: The migration's own lists of dropped and added indexes.
_MIGRATION = _load_migration()
_INT4_MAX = 2**31 - 1

_WIDENED = {
    ("journals", "id"),
    ("journals", "reply_to_id"),
    ("journal_details", "id"),
    ("journal_details", "journal_id"),
    ("reactions", "journal_id"),
    ("mentions", "journal_id"),
    ("notifications", "journal_id"),
    ("entity_links", "source_journal_id"),
    ("relation_history_fix_0107", "journal_detail_id"),
    ("search_sources", "entity_id"),
    ("search_chunks", "id"),
    ("chunk_embeddings", "chunk_id"),
    ("attachments", "container_id"),
    ("import_id_map", "target_id"),
}
_SEQUENCES = ("journals_id_seq", "journal_details_id_seq", "search_chunks_id_seq")
#: Indexes 0114 kept that the schema guard has called redundant since a later change taught it that
#: an index led by expressions can cover one too: the column of ``ix_tags_project_id`` (from 0024)
#: leads ``uq_tags_project_name_lower (project_id, lower(name))``. Migration 0154 drops it and its
#: downgrade builds it again, so the schema at 0114 and 0113 still has it.
_REDUNDANT_UNTIL_0154 = frozenset({"ix_tags_project_id"})


def _alembic(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=_REPO_ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
    )


def _alembic_ok(*args: str) -> None:
    result = _alembic(*args)
    assert result.returncode == 0, result.stdout + result.stderr


async def _execute(sql: str, **params) -> list:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            return list(result.all()) if result.returns_rows else []
    finally:
        await engine.dispose()


_SEED = """
WITH u AS (INSERT INTO users (login, email, display_name) VALUES ('m114_user', 'm114@example.com', 'M114')
           RETURNING id),
     s AS (INSERT INTO issue_statuses (name) VALUES ('M114 New') RETURNING id),
     t AS (INSERT INTO trackers (name) VALUES ('M114 Bug') RETURNING id),
     pr AS (INSERT INTO issue_priorities (name) VALUES ('M114 Normal') RETURNING id),
     p AS (INSERT INTO projects (name, identifier, key, path) VALUES ('M114', 'm114', 'MCXIV', 'x') RETURNING id)
INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id, author_id,
                    subject, lock_version)
SELECT p.id, 'MCXIV', g, t.id, s.id, pr.id, u.id, 'M114 issue ' || g, 0
  FROM u, s, t, pr, p, generate_series(1, 5) g;
UPDATE projects SET path = id::text WHERE key = 'MCXIV';
INSERT INTO journals (issue_id, project_id, user_id, sequence, notes)
SELECT i.id, i.project_id, i.author_id, g, 'M114 note ' || g FROM issues i, generate_series(1, 20) g
 WHERE i.project_key = 'MCXIV';
UPDATE journals j SET reply_to_id = prev.id FROM journals prev
 WHERE prev.issue_id = j.issue_id AND prev.sequence = j.sequence - 1
   AND j.project_id = (SELECT id FROM projects WHERE key = 'MCXIV');
INSERT INTO journal_details (journal_id, property, prop_key, old_value, new_value)
SELECT j.id, 'attr', 'subject', 'a', 'b' FROM journals j JOIN projects p ON p.id = j.project_id WHERE p.key = 'MCXIV';
INSERT INTO reactions (journal_id, user_id, emoji)
SELECT j.id, j.user_id, 'thumbs_up' FROM journals j JOIN projects p ON p.id = j.project_id WHERE p.key = 'MCXIV';
INSERT INTO search_sources (source_type, entity_id, project_id)
SELECT 'journal', j.id, j.project_id FROM journals j JOIN projects p ON p.id = j.project_id WHERE p.key = 'MCXIV';
INSERT INTO search_chunks (source_id, chunk_index, content)
SELECT s.id, g, 'M114 chunk' FROM search_sources s JOIN projects p ON p.id = s.project_id, generate_series(0, 1) g
 WHERE p.key = 'MCXIV';
INSERT INTO embedding_models (name, provider, model_name, dimensions) VALUES ('m114-mock', 'mock', 'm114', 3);
INSERT INTO chunk_embeddings (chunk_id, model_id, embedding)
SELECT c.id, (SELECT id FROM embedding_models WHERE name = 'm114-mock'), '[1,2,3]'
  FROM search_chunks c JOIN search_sources s ON s.id = c.source_id JOIN projects p ON p.id = s.project_id
 WHERE p.key = 'MCXIV';
"""

_CLEANUP = """
DELETE FROM projects WHERE key = 'MCXIV';
DELETE FROM embedding_models WHERE name = 'm114-mock';
DELETE FROM users WHERE login = 'm114_user';
DELETE FROM trackers WHERE name = 'M114 Bug';
DELETE FROM issue_statuses WHERE name = 'M114 New';
DELETE FROM issue_priorities WHERE name = 'M114 Normal';
"""

_FINGERPRINT = """
SELECT (SELECT count(*) || ':' || sum(j.id) || ':' || sum(j.reply_to_id) FROM journals j
         JOIN projects p ON p.id = j.project_id WHERE p.key = 'MCXIV'),
       (SELECT count(*) || ':' || sum(d.id) || ':' || sum(d.journal_id) FROM journal_details d
         JOIN journals j ON j.id = d.journal_id JOIN projects p ON p.id = j.project_id WHERE p.key = 'MCXIV'),
       (SELECT count(*) || ':' || sum(r.journal_id) FROM reactions r
         JOIN journals j ON j.id = r.journal_id JOIN projects p ON p.id = j.project_id WHERE p.key = 'MCXIV'),
       (SELECT count(*) || ':' || sum(c.id) || ':' || sum(s.entity_id) FROM search_chunks c
         JOIN search_sources s ON s.id = c.source_id JOIN projects p ON p.id = s.project_id WHERE p.key = 'MCXIV'),
       (SELECT count(*) || ':' || sum(e.chunk_id) FROM chunk_embeddings e
         JOIN embedding_models m ON m.id = e.model_id WHERE m.name = 'm114-mock')
"""


async def _run_script(script: str) -> None:
    for statement in (part.strip() for part in script.split(";")):
        if statement:
            await _execute(statement)


async def _types() -> dict[tuple[str, str], str]:
    rows = await _execute(
        "SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_schema = 'public'"
    )
    return {(str(table), str(column)): str(kind) for table, column, kind in rows if (table, column) in _WIDENED}


async def _sequence_types() -> dict[str, str]:
    rows = await _execute(
        "SELECT sequencename, data_type::text FROM pg_sequences WHERE sequencename = ANY(:names)",
        names=list(_SEQUENCES),
    )
    return {str(name): str(kind) for name, kind in rows}


async def _schema() -> tuple[dict, dict]:
    """Every index definition (partitions included) and every column type of the model schemas."""
    indexes = await _execute(
        "SELECT schemaname, indexname, indexdef FROM pg_indexes WHERE schemaname IN ('public', 'conv')"
    )
    columns = await _execute(
        "SELECT table_schema, table_name, column_name, data_type FROM information_schema.columns "
        "WHERE table_schema IN ('public', 'conv')"
    )
    return (
        {(schema, name): definition for schema, name, definition in indexes},
        {(schema, table, column): kind for schema, table, column, kind in columns},
    )


async def _redundant_index_names() -> set[str]:
    """The indexes the schema guard calls redundant, compared by definition."""
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.connect() as conn:
            found = redundant_indexes(await load_indexes(conn))
    finally:
        await engine.dispose()
    return {entry.split(": ", 1)[1].split(" (")[0] for entry in found}


async def _index_names(names) -> set[str]:
    rows = await _execute("SELECT indexname FROM pg_indexes WHERE indexname = ANY(:names)", names=list(names))
    return {str(name) for (name,) in rows}


async def _assert_at_0114() -> None:
    assert await _types() == dict.fromkeys(_WIDENED, "bigint")
    assert await _sequence_types() == dict.fromkeys(_SEQUENCES, "bigint")
    assert await _index_names(_MIGRATION._DROPPED) == set()
    assert await _index_names(_MIGRATION._ADDED) == set(_MIGRATION._ADDED)
    # Each dropped index names the index that covers it, and that one is there.
    covers = {cover for _definition, cover in _MIGRATION._DROPPED.values()}
    assert await _index_names(covers) == covers
    assert await _redundant_index_names() == _REDUNDANT_UNTIL_0154
    # The partitions follow the parent: none keeps an index on event_type or user_id alone.
    leftovers = await _execute(
        "SELECT indexname FROM pg_indexes WHERE tablename LIKE 'security_audit_logs%' "
        "AND (indexdef LIKE '%(event_type)' OR indexdef LIKE '%(user_id)')"
    )
    assert leftovers == []


async def _assert_at_0113() -> None:
    assert await _types() == dict.fromkeys(_WIDENED, "integer")
    assert await _sequence_types() == dict.fromkeys(_SEQUENCES, "integer")
    assert await _index_names(_MIGRATION._ADDED) == set()
    # The dropped indexes are back, and they are exactly the ones the guard calls redundant.
    assert await _redundant_index_names() == set(_MIGRATION._DROPPED) | _REDUNDANT_UNTIL_0154


async def test_upgrade_downgrade_upgrade_keeps_the_data() -> None:
    try:
        # The seed writes chunk_embeddings as 0114 has it (one table, no partition per model).
        _alembic_ok("downgrade", "0114")
        await _run_script(_SEED)
        before = await _execute(_FINGERPRINT)
        assert before[0][0].startswith("100:")
        schema = await _schema()
        await _assert_at_0114()

        _alembic_ok("downgrade", "0113")
        await _assert_at_0113()
        assert await _execute(_FINGERPRINT) == before

        _alembic_ok("upgrade", "0114")
        await _assert_at_0114()
        assert await _execute(_FINGERPRINT) == before
        # Every index and column type is as it was, the audit log partitions included.
        assert await _schema() == schema
    finally:
        try:
            _alembic_ok("upgrade", "head")
        finally:
            await _run_script(_CLEANUP)


async def test_downgrade_refuses_an_id_past_integer() -> None:
    try:
        # The seed writes chunk_embeddings as 0114 has it (one table, no partition per model).
        _alembic_ok("downgrade", "0114")
        await _run_script(_SEED)
        await _execute(
            "INSERT INTO journals (id, issue_id, project_id, user_id, sequence) "
            "SELECT :big, i.id, i.project_id, i.author_id, 99 FROM issues i "
            "WHERE i.project_key = 'MCXIV' AND i.sequence_number = 1",
            big=_INT4_MAX + 5,
        )
        result = _alembic("downgrade", "0113")
        assert result.returncode != 0
        assert f"journals.id holds {_INT4_MAX + 5}, above the INTEGER range" in result.stdout + result.stderr
        # Nothing changed: still the 0114 shape.
        await _assert_at_0114()
    finally:
        try:
            _alembic_ok("upgrade", "head")
        finally:
            await _run_script(_CLEANUP)


async def test_downgrade_refuses_a_sequence_past_integer() -> None:
    saved = (await _execute("SELECT last_value, is_called FROM search_chunks_id_seq"))[0]
    try:
        _alembic_ok("downgrade", "0114")
        await _execute("SELECT setval('search_chunks_id_seq', :big)", big=_INT4_MAX + 7)
        result = _alembic("downgrade", "0113")
        assert result.returncode != 0
        output = result.stdout + result.stderr
        assert f"sequence search_chunks_id_seq is at {_INT4_MAX + 7}, above the INTEGER range" in output
        await _assert_at_0114()
    finally:
        await _execute("SELECT setval('search_chunks_id_seq', :value, :called)", value=saved[0], called=saved[1])
        _alembic_ok("upgrade", "head")
