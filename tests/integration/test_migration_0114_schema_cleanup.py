"""Migration 0114: BIGINT keys, redundant indexes dropped, bare foreign keys indexed; and its downgrade.

On a database holding journals, details, reactions, search chunks and
embeddings (committed, so Alembic's own connection sees them): the upgrade
widens the columns and sequences and swaps the indexes, the downgrade puts back
``integer`` and the old indexes, and a second upgrade gives the 0114 shape
again, with every row and id kept throughout.

The downgrade refuses, naming the column or the sequence, when an id has gone
past the INTEGER range, and changes nothing.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at head
and the seeded rows are always deleted, even when an assertion fails half-way.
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
# A sample of each kind of change; the migration's own lists hold them all.
_DROPPED = ("idx_issue_display_key", "ix_journals_issue_id", "ix_security_audit_user_id", "ix_wf_transitions_lookup")
_ADDED = ("ix_credential_audit_logs_credential_id", "ix_workflow_transitions_role_id", "ix_wiki_pages_deleted_by_id")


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
UPDATE journals SET reply_to_id = id - 1
 WHERE project_id = (SELECT id FROM projects WHERE key = 'MCXIV') AND sequence > 1;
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


async def _types() -> set[str]:
    rows = await _execute(
        "SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_schema = 'public'"
    )
    return {str(kind) for table, column, kind in rows if (table, column) in _WIDENED}


async def _sequence_types() -> set[str]:
    rows = await _execute(
        "SELECT data_type::text FROM pg_sequences WHERE sequencename = ANY(:names)", names=list(_SEQUENCES)
    )
    return {str(kind) for (kind,) in rows}


async def _indexes(names: tuple[str, ...]) -> set[str]:
    rows = await _execute("SELECT indexname FROM pg_indexes WHERE indexname = ANY(:names)", names=list(names))
    return {str(name) for (name,) in rows}


async def _assert_at_0114() -> None:
    assert await _types() == {"bigint"}
    assert await _sequence_types() == {"bigint"}
    assert await _indexes(_DROPPED) == set()
    assert await _indexes(_ADDED) == set(_ADDED)
    # The partitions follow the parent: none keeps an index on event_type or user_id alone.
    leftovers = await _execute(
        "SELECT indexname FROM pg_indexes WHERE tablename LIKE 'security_audit_logs%' "
        "AND (indexdef LIKE '%(event_type)' OR indexdef LIKE '%(user_id)' OR indexdef LIKE '%brin%')"
    )
    assert leftovers == []


async def _assert_at_0113() -> None:
    assert await _types() == {"integer"}
    assert await _sequence_types() == {"integer"}
    assert await _indexes(_DROPPED) == set(_DROPPED)
    assert await _indexes(_ADDED) == set()


async def test_upgrade_downgrade_upgrade_keeps_the_data() -> None:
    try:
        await _run_script(_SEED)
        before = await _execute(_FINGERPRINT)
        assert before[0][0].startswith("100:")
        await _assert_at_0114()

        _alembic_ok("downgrade", "0113")
        await _assert_at_0113()
        assert await _execute(_FINGERPRINT) == before

        _alembic_ok("upgrade", "0114")
        await _assert_at_0114()
        assert await _execute(_FINGERPRINT) == before
    finally:
        _alembic_ok("upgrade", "head")
        await _run_script(_CLEANUP)


async def test_downgrade_refuses_an_id_past_integer() -> None:
    try:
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
        _alembic_ok("upgrade", "head")
        await _run_script(_CLEANUP)


async def test_downgrade_refuses_a_sequence_past_integer() -> None:
    saved = (await _execute("SELECT last_value, is_called FROM search_chunks_id_seq"))[0]
    try:
        await _execute("SELECT setval('search_chunks_id_seq', :big)", big=_INT4_MAX + 7)
        result = _alembic("downgrade", "0113")
        assert result.returncode != 0
        output = result.stdout + result.stderr
        assert f"sequence search_chunks_id_seq is at {_INT4_MAX + 7}, above the INTEGER range" in output
        await _assert_at_0114()
    finally:
        await _execute("SELECT setval('search_chunks_id_seq', :value, :called)", value=saved[0], called=saved[1])
        _alembic_ok("upgrade", "head")
