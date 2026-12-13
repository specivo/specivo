"""Migration 0139: the audit throttle's claim index; concept mentions record who rejected them.

Seeded at 0138: a person, an agent with an API key, an issue with three
rejected mentions and one not rejected. The first has two ``link_rejected``
rows (the newer one, through the key for the person, wins), the second one
naming an API key that no longer exists, the third none. The upgrade fills
in who rejected each as far as the log says; the downgrade drops the
columns and the index.

Runs Alembic in a subprocess against the test database, so it changes schema
shared by every test and is marked ``serial``. The upgrade always ends at
head, even when an assertion fails half-way. Rows it inserts are committed
for real and deleted at the end.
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
_KEY = "MRJB"
_NAME = "M139"
_COLUMNS = {"rejected_by_id", "rejected_via_api_key_id", "rejected_on_behalf_of_id"}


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


async def _one(sql: str, **params: object) -> int:
    [(value,)] = await _execute(sql, **params)
    return int(value)


async def _cleanup() -> None:
    await _execute("DELETE FROM security_audit_logs WHERE details ->> 'm139' = 'yes'")
    await _execute("DELETE FROM projects WHERE key = :key", key=_KEY)
    await _execute("DELETE FROM api_keys WHERE name = 'm139-key'")
    await _execute("DELETE FROM users WHERE login IN ('m139_person', 'm139_agent')")
    for table in ("trackers", "issue_statuses", "issue_priorities"):
        await _execute(f"DELETE FROM {table} WHERE name = :name", name=_NAME)


async def _rejected_row(mention: int, user: int, details: dict, minutes_ago: int) -> None:
    await _execute(
        "INSERT INTO security_audit_logs (event_type, user_id, resource_type, resource_id, details, created_at)"
        " VALUES ('link_rejected', :u, 'concept_mention', :m, CAST(:d AS jsonb), now() - make_interval(mins => :ago))",
        u=user,
        m=mention,
        d=json.dumps({**details, "m139": "yes"}),
        ago=minutes_ago,
    )


async def _seed() -> dict[str, int]:
    person = await _one(
        "INSERT INTO users (login, email, display_name) VALUES ('m139_person', 'm139p@example.com', 'P') RETURNING id"
    )
    agent = await _one(
        "INSERT INTO users (login, email, display_name, is_service_account, works_for_id)"
        " VALUES ('m139_agent', 'm139a@example.com', 'A', true, :p) RETURNING id",
        p=person,
    )
    key = await _one(
        "INSERT INTO api_keys (user_id, name, key_hash, key_prefix) VALUES (:u, 'm139-key', 'm139-hash', 'm139')"
        " RETURNING id",
        u=agent,
    )
    status = await _one("INSERT INTO issue_statuses (name) VALUES (:n) RETURNING id", n=_NAME)
    tracker = await _one("INSERT INTO trackers (name) VALUES (:n) RETURNING id", n=_NAME)
    priority = await _one("INSERT INTO issue_priorities (name) VALUES (:n) RETURNING id", n=_NAME)
    project = await _one(
        "INSERT INTO projects (name, identifier, key, path) VALUES ('M139', 'm139', :key, 'x') RETURNING id", key=_KEY
    )
    issue = await _one(
        "INSERT INTO issues (project_id, project_key, sequence_number, tracker_id, status_id, priority_id,"
        " author_id, subject, lock_version) VALUES (:p, :key, 1, :t, :s, :pr, :u, 'M139 issue', 0) RETURNING id",
        p=project,
        key=_KEY,
        t=tracker,
        s=status,
        pr=priority,
        u=person,
    )
    mentions = {}
    for name, rejected in (("keyed", True), ("gone_key", True), ("unlogged", True), ("open", False)):
        concept = await _one(
            "INSERT INTO entity_concepts (project_id, name, normalized, kind) VALUES (:p, :n, :n, 'term') RETURNING id",
            p=project,
            n=f"m139 {name}",
        )
        mentions[name] = await _one(
            "INSERT INTO concept_mentions (concept_id, source_issue_id, passage, span_start, span_end, confidence,"
            " origin, rejected_at) VALUES (:c, :i, 'text', 0, 4, 0.5, 'llm', CASE WHEN :r THEN now() END)"
            " RETURNING id",
            c=concept,
            i=issue,
            r=rejected,
        )
    await _rejected_row(mentions["keyed"], person, {"edge": "x"}, 30)
    await _rejected_row(mentions["keyed"], agent, {"api_key_id": key, "on_behalf_of": person}, 5)
    await _rejected_row(mentions["gone_key"], agent, {"api_key_id": key + 100000, "on_behalf_of": person}, 5)
    await _rejected_row(mentions["open"], person, {}, 5)
    return {"person": person, "agent": agent, "key": key, **mentions}


async def _columns() -> set[str]:
    rows = await _execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'concept_mentions'")
    return {row[0] for row in rows}


async def _claim_index() -> list:
    return await _execute(
        "SELECT indexdef FROM pg_indexes WHERE tablename = 'security_audit_logs'"
        " AND indexname = 'ix_security_audit_throttle_claim'"
    )


async def test_upgrade_backfills_who_rejected_and_downgrade_restores_the_schema() -> None:
    await _cleanup()
    _alembic("downgrade", "0138")
    try:
        assert not await _claim_index()
        ids = await _seed()
        _alembic("upgrade", "0139")

        assert await _claim_index()
        rows = await _execute(
            "SELECT id, rejected_by_id, rejected_via_api_key_id, rejected_on_behalf_of_id FROM concept_mentions"
            " WHERE id IN (:a, :b, :c, :d)",
            a=ids["keyed"],
            b=ids["gone_key"],
            c=ids["unlogged"],
            d=ids["open"],
        )
        found = {row[0]: tuple(row[1:]) for row in rows}
        assert found == {
            ids["keyed"]: (ids["agent"], ids["key"], ids["person"]),
            ids["gone_key"]: (ids["agent"], None, ids["person"]),
            ids["unlogged"]: (None, None, None),
            ids["open"]: (None, None, None),
        }

        _alembic("downgrade", "0138")
        assert not (_COLUMNS & await _columns())
        assert not await _claim_index()
        assert (
            await _one(
                "SELECT count(*) FROM concept_mentions WHERE id = :m AND rejected_at IS NOT NULL", m=ids["keyed"]
            )
            == 1
        )
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
    assert _COLUMNS <= await _columns()
