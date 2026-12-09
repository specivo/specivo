"""Migration 0130 gives every existing concept one primary term, and its downgrade keeps concepts and mentions.

Seeded at 0129 with two extracted concepts, each with a mention, and a custom role. The upgrade adds
the glossary columns (existing concepts stay extracted), ``concept_terms`` with one primary term per
concept copied from its name, and ``match_count`` 1 on every mention; it grants ``manage_glossary``
to no role. The downgrade removes the terms, the columns and the permission, and keeps the concepts
and their mentions.

Runs Alembic in a subprocess against the test database, so it changes schema shared by every test and
is marked ``serial``. The upgrade always ends at head, even when an assertion fails half-way. Rows it
inserts are committed for real and deleted at the end.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_KEY = "MGG"
_ROLE = "Mig0130 curator"
_NAME = "Mig0130 lookup"
_NEW_COLUMNS = {
    "description",
    "curated_at",
    "curated_origin",
    "curated_by_id",
    "curated_via_api_key_id",
    "curated_agent_session_id",
    "curated_on_behalf_of_id",
    "curated_autonomous",
    "archived_at",
    "updated_at",
}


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
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    await _execute("DELETE FROM roles WHERE name = :name", name=_ROLE)
    await _execute("DELETE FROM users WHERE login = 'mig0130_author'")
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"DELETE FROM {table} WHERE name = :name", name=_NAME)


async def _columns(table: str) -> set[str]:
    rows = await _execute("SELECT column_name FROM information_schema.columns WHERE table_name = :t", t=table)
    return {r[0] for r in rows}


async def _has_terms_table() -> bool:
    return bool(await _execute("SELECT 1 FROM information_schema.tables WHERE table_name = 'concept_terms'"))


async def _concepts() -> list[tuple]:
    return await _execute(
        "SELECT c.normalized, count(m.id) FROM entity_concepts c JOIN projects p ON p.id = c.project_id"
        " LEFT JOIN concept_mentions m ON m.concept_id = c.id WHERE p.key = :key GROUP BY c.normalized"
        " ORDER BY c.normalized",
        key=_KEY,
    )


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration MGG', 'mgg', :key, 'mgg', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO roles (name, position, assignable, builtin, permissions, issues_visibility)"
        " VALUES (:name, 90, true, 0, CAST(:perms AS jsonb), 'default')",
        name=_ROLE,
        perms=json.dumps(["view_issues", "view_wiki"]),
    )
    await _execute(
        "INSERT INTO users (login, email, display_name, status, is_admin)"
        " VALUES ('mig0130_author', 'author@example.com', 'Author', 'active', false)"
    )
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"INSERT INTO {table} (name) VALUES (:name)", name=_NAME)
    await _execute(
        "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id,"
        " author_id, subject, lock_version)"
        " SELECT p.id, p.key, 1, t.id, s.id, pr.id, u.id, 'Gateway and ledger', 0"
        " FROM projects p, trackers t, issue_statuses s, issue_priorities pr, users u"
        " WHERE p.key = :key AND t.name = :name AND s.name = :name AND pr.name = :name"
        " AND u.login = 'mig0130_author'",
        key=_KEY,
        name=_NAME,
    )
    for name, normalized in (("Billing Gateway", "billing gateway"), ("Ledger", "ledger")):
        await _execute(
            "INSERT INTO entity_concepts (project_id, name, normalized, kind)"
            " SELECT id, :name, :normalized, 'feature' FROM projects WHERE key = :key",
            name=name,
            normalized=normalized,
            key=_KEY,
        )
        await _execute(
            "INSERT INTO concept_mentions (concept_id, source_issue_id, passage, span_start, span_end, confidence,"
            " origin) SELECT c.id, i.id, :name, 0, 5, 0.9, 'llm' FROM entity_concepts c, issues i"
            " WHERE c.normalized = :normalized AND i.project_key = :key AND c.project_id = i.project_id",
            name=name,
            normalized=normalized,
            key=_KEY,
        )


async def test_upgrade_gives_each_concept_a_primary_term_and_downgrade_keeps_concepts() -> None:
    await _cleanup()
    try:
        _alembic("downgrade", "0129")
        assert not await _has_terms_table()
        assert not _NEW_COLUMNS & await _columns("entity_concepts")
        await _seed()
        assert await _concepts() == [("billing gateway", 1), ("ledger", 1)]

        _alembic("upgrade", "0130")
        assert _NEW_COLUMNS <= await _columns("entity_concepts")
        terms = await _execute(
            "SELECT t.term, t.normalized, t.is_primary, t.match_case, c.curated_at IS NULL, c.updated_at = c.created_at"
            " FROM concept_terms t JOIN entity_concepts c ON c.id = t.concept_id"
            " JOIN projects p ON p.id = c.project_id WHERE p.key = :key ORDER BY t.normalized",
            key=_KEY,
        )
        assert terms == [
            ("Billing Gateway", "billing gateway", True, False, True, True),
            ("Ledger", "ledger", True, False, True, True),
        ]
        counts = await _execute(
            "SELECT m.match_count FROM concept_mentions m JOIN entity_concepts c ON c.id = m.concept_id"
            " JOIN projects p ON p.id = c.project_id WHERE p.key = :key",
            key=_KEY,
        )
        assert [r[0] for r in counts] == [1, 1]
        perms = await _execute("SELECT permissions FROM roles WHERE name = :name", name=_ROLE)
        assert set(perms[0][0]) == {"view_issues", "view_wiki"}
        await _execute(
            "UPDATE roles SET permissions = permissions || '[\"manage_glossary\"]'::jsonb WHERE name = :name",
            name=_ROLE,
        )

        _alembic("downgrade", "0129")
        assert not await _has_terms_table()
        assert not _NEW_COLUMNS & await _columns("entity_concepts")
        assert "match_count" not in await _columns("concept_mentions")
        assert await _concepts() == [("billing gateway", 1), ("ledger", 1)]
        perms = await _execute("SELECT permissions FROM roles WHERE name = :name", name=_ROLE)
        assert set(perms[0][0]) == {"view_issues", "view_wiki"}
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
