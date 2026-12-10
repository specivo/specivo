"""Migration 0132 adds meeting outcomes and keeps existing decisions and mentions; its downgrade drops only the new.

Seeded at 0131: a project with an issue, a meeting, a decision sourced in the issue and a concept
mentioned in the issue. The upgrade keeps both as they were and accepts a decision sourced in a
passage, a mention in a passage, an action item and a dismissal of its finding. The downgrade
deletes the passage mention and the dismissal, drops the action items, nulls the decision's meeting
source (the decision stays), and keeps the issue mention and the issue-sourced decision.

Runs Alembic in a subprocess against the test database, so it changes schema shared by every test and
is marked ``serial``. The upgrade always ends at head, even when an assertion fails half-way. Rows it
inserts are committed for real and deleted at the end.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_KEY = "MGO"
_LOGIN = "mig0132_author"
_NAME = "Mig0132 lookup"
_PASSAGE = str(uuid.UUID("00000000-0000-4000-8000-000000000132"))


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
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"DELETE FROM {table} WHERE name = :name", name=_NAME)


async def _columns(table: str) -> set[str]:
    rows = await _execute("SELECT column_name FROM information_schema.columns WHERE table_name = :t", t=table)
    return {r[0] for r in rows}


async def _has_table(name: str) -> bool:
    return bool(await _execute("SELECT 1 FROM information_schema.tables WHERE table_name = :t", t=name))


async def _seed() -> None:
    await _execute(
        "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
        " VALUES ('Migration MGO', 'mgo', :key, 'mgo', 1, false, false, 0)",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO users (login, email, display_name, status, is_admin)"
        " VALUES (:login, 'mig0132@example.com', 'Author', 'active', false)",
        login=_LOGIN,
    )
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"INSERT INTO {table} (name) VALUES (:name)", name=_NAME)
    await _execute(
        "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id,"
        " author_id, subject, lock_version)"
        " SELECT p.id, p.key, 1, t.id, s.id, pr.id, u.id, 'Gateway rollout', 0"
        " FROM projects p, trackers t, issue_statuses s, issue_priorities pr, users u"
        " WHERE p.key = :key AND t.name = :name AND s.name = :name AND pr.name = :name AND u.login = :login",
        key=_KEY,
        name=_NAME,
        login=_LOGIN,
    )
    await _execute(
        "INSERT INTO meetings (project_id, number, title, starts_at, lock_version, conversation_id)"
        " SELECT id, 1, 'Weekly planning', now(), 1, 9013201 FROM projects WHERE key = :key",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO decisions (project_id, number, title, statement, author_id, origin, lock_version,"
        " source_issue_id) SELECT p.id, 1, 'Use the gateway', 'One gateway.', u.id, 'person', 1, i.id"
        " FROM projects p, users u, issues i WHERE p.key = :key AND u.login = :login AND i.project_id = p.id",
        key=_KEY,
        login=_LOGIN,
    )
    await _execute(
        "INSERT INTO entity_concepts (project_id, name, normalized, kind)"
        " SELECT id, 'Gateway', 'gateway', 'feature' FROM projects WHERE key = :key",
        key=_KEY,
    )
    await _execute(
        "INSERT INTO concept_mentions (concept_id, source_issue_id, passage, span_start, span_end, confidence, origin)"
        " SELECT c.id, i.id, 'Gateway', 0, 7, 0.9, 'llm' FROM entity_concepts c"
        " JOIN issues i ON i.project_id = c.project_id"
        " JOIN projects p ON p.id = c.project_id WHERE p.key = :key",
        key=_KEY,
    )


async def _add_outcomes() -> None:
    """At 0132: a decision from a passage, a passage mention, an action item and a dismissal of its finding."""
    await _execute(
        "INSERT INTO decisions (project_id, number, title, statement, author_id, origin, lock_version,"
        " source_meeting_id, source_passage_id) SELECT p.id, 2, 'Hosted export', 'Hosted first.', u.id, 'person',"
        " 1, m.id, CAST(:passage AS uuid) FROM projects p, users u, meetings m"
        " WHERE p.key = :key AND u.login = :login AND m.project_id = p.id",
        key=_KEY,
        login=_LOGIN,
        passage=_PASSAGE,
    )
    await _execute(
        "INSERT INTO concept_mentions (concept_id, source_meeting_id, source_passage_id, passage, span_start, span_end,"
        " confidence, origin) SELECT c.id, m.id, CAST(:passage AS uuid), 'Gateway', 0, 7, 1.0, 'rule'"
        " FROM entity_concepts c"
        " JOIN meetings m ON m.project_id = c.project_id JOIN projects p ON p.id = c.project_id WHERE p.key = :key",
        key=_KEY,
        passage=_PASSAGE,
    )
    await _execute(
        "INSERT INTO meeting_action_items (meeting_id, project_id, text, source_passage_id, origin)"
        " SELECT m.id, m.project_id, 'Send the export sample', CAST(:passage AS uuid), 'person'"
        " FROM meetings m JOIN projects p ON p.id = m.project_id WHERE p.key = :key",
        key=_KEY,
        passage=_PASSAGE,
    )
    await _execute(
        "INSERT INTO knowledge_finding_dismissals (project_id, rule, subject_action_item_id, fingerprint,"
        " dismissed_by_id) SELECT a.project_id, 'action_item_without_issue', a.id, repeat('a', 64), u.id"
        " FROM meeting_action_items a JOIN projects p ON p.id = a.project_id, users u"
        " WHERE p.key = :key AND u.login = :login",
        key=_KEY,
        login=_LOGIN,
    )


async def _decisions() -> list[tuple]:
    return await _execute(
        "SELECT d.number, d.source_issue_id IS NOT NULL FROM decisions d JOIN projects p ON p.id = d.project_id"
        " WHERE p.key = :key ORDER BY d.number",
        key=_KEY,
    )


async def _mentions() -> list[tuple]:
    return await _execute(
        "SELECT m.source_issue_id IS NOT NULL FROM concept_mentions m JOIN entity_concepts c ON c.id = m.concept_id"
        " JOIN projects p ON p.id = c.project_id WHERE p.key = :key ORDER BY m.id",
        key=_KEY,
    )


async def test_upgrade_keeps_existing_outcomes_and_downgrade_drops_only_the_meeting_ones() -> None:
    await _cleanup()
    try:
        _alembic("downgrade", "0131")
        assert not await _has_table("meeting_action_items")
        assert "source_passage_id" not in await _columns("concept_mentions")
        await _seed()

        _alembic("upgrade", "0132")
        assert {"source_meeting_id", "source_passage_id"} <= await _columns("decisions")
        assert {"source_meeting_id", "source_passage_id"} <= await _columns("concept_mentions")
        assert "subject_action_item_id" in await _columns("knowledge_finding_dismissals")
        assert await _decisions() == [(1, True)]
        assert await _mentions() == [(True,)]
        await _add_outcomes()
        assert await _decisions() == [(1, True), (2, False)]
        assert await _mentions() == [(True,), (False,)]
        with pytest.raises(IntegrityError, match="ck_concept_mentions_one_source"):
            await _execute(
                "INSERT INTO concept_mentions (concept_id, source_passage_id, passage, span_start, span_end,"
                " confidence, origin) SELECT c.id, gen_random_uuid(), 'Gateway', 0, 7, 1.0, 'rule'"
                " FROM entity_concepts c JOIN projects p ON p.id = c.project_id WHERE p.key = :key",
                key=_KEY,
            )
        with pytest.raises(IntegrityError, match="ck_decisions_one_source"):
            await _execute(
                "UPDATE decisions SET source_passage_id = gen_random_uuid() WHERE source_issue_id IS NOT NULL"
            )

        _alembic("downgrade", "0131")
        assert not await _has_table("meeting_action_items")
        assert "source_meeting_id" not in await _columns("decisions")
        assert "subject_action_item_id" not in await _columns("knowledge_finding_dismissals")
        assert await _decisions() == [(1, True), (2, False)]
        assert await _mentions() == [(True,)]
        dismissals = await _execute(
            "SELECT count(*) FROM knowledge_finding_dismissals d JOIN projects p ON p.id = d.project_id"
            " WHERE p.key = :key",
            key=_KEY,
        )
        assert dismissals == [(0,)]
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
