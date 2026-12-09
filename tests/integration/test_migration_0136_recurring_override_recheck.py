"""Migration 0136 checks stored occurrence overrides again, drops failing fields, audits each change.

Seeded at 0135 (the upgrade is data only): a project with an issue metadata
schema for the template tracker and a project-wide one, a second project
without schemas, an active and an inactive priority, and overrides saved
before their fields were checked:

- ``clean``: every field valid (an active priority, a metadata key the
  schemas allow): untouched, not audited;
- ``mixed``: a valid subject and description kept; an unknown key, a null, a
  text estimate, an inactive priority and an invalid metadata key dropped; a
  valid metadata key kept;
- ``ghost_priority``: a priority that does not exist, an id sent as text;
- ``whole_metadata``: metadata breaking a rule over the whole object
  (``maxProperties``): the metadata field goes;
- ``not_an_object``: a payload that is a list: becomes ``{}``;
- ``no_schemas``: metadata in the project without schemas is kept; a huge
  estimate is dropped;
- a skip with a payload-less row is not looked at.

A second upgrade (after a downgrade, which changes nothing) changes and
audits nothing more. Runs Alembic in a subprocess against the test database
(``serial``); the upgrade always ends at head. Rows it inserts are committed
for real and deleted at the end.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_KEYS = ("MROA", "MROB")
_USER = "migration_0136_author"
_TRACKER = "Migration 0136 Task"
_OTHER_TRACKER = "Migration 0136 Bug"
_ACTIVE = "Migration 0136 Normal"
_INACTIVE = "Migration 0136 Retired"
_EVENT = "recurring_override_cleaned"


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
    await _execute(
        "DELETE FROM security_audit_logs WHERE event_type = :event AND project_id IN"
        " (SELECT id FROM projects WHERE key = ANY(:keys))",
        event=_EVENT,
        keys=list(_KEYS),
    )
    # Patterns, their exceptions and the schemas go with the project (ON DELETE CASCADE).
    await _execute("DELETE FROM projects WHERE key = ANY(:keys)", keys=list(_KEYS))
    await _execute("DELETE FROM users WHERE login = :login", login=_USER)
    await _execute("DELETE FROM trackers WHERE name IN (:a, :b)", a=_TRACKER, b=_OTHER_TRACKER)
    await _execute("DELETE FROM issue_priorities WHERE name IN (:a, :b)", a=_ACTIVE, b=_INACTIVE)


async def _id(sql: str, **params: object) -> int:
    rows = await _execute(sql, **params)
    return int(rows[0][0])


async def _schema(project: str, tracker: str | None, name: str, definition: dict) -> None:
    await _execute(
        "INSERT INTO metadata_schemas (project_id, tracker_id, content_type, name, schema_definition)"
        " SELECT p.id, (SELECT id FROM trackers WHERE name = :tracker), 'issue', :name, CAST(:definition AS jsonb)"
        " FROM projects p WHERE p.key = :key",
        key=project,
        tracker=tracker,
        name=name,
        definition=json.dumps(definition),
    )


async def _pattern(project: str, name: str, template_metadata: dict) -> int:
    return await _id(
        "INSERT INTO recurring_patterns (project_id, author_id, name, template_tracker_id, template_subject, freq,"
        " dtstart, template_metadata)"
        " SELECT p.id, u.id, :name, t.id, :name, 'daily', '2026-01-01T09:00:00+00:00', CAST(:meta AS jsonb)"
        " FROM projects p, users u, trackers t WHERE p.key = :key AND u.login = :login AND t.name = :tracker"
        " RETURNING id",
        key=project,
        name=name,
        login=_USER,
        tracker=_TRACKER,
        meta=json.dumps(template_metadata),
    )


async def _exception(pattern_id: int, day: int, kind: str, payload: Any) -> int:
    return await _id(
        "INSERT INTO recurrence_exceptions (recurring_pattern_id, occurrence_at, kind, override_payload)"
        " VALUES (:pattern, :at, :kind, CAST(:payload AS jsonb)) RETURNING id",
        pattern=pattern_id,
        at=datetime(2026, 1, day, 9, 0, tzinfo=UTC),
        kind=kind,
        payload=None if payload is None else json.dumps(payload),
    )


async def _seed() -> tuple[dict[str, int], dict[str, Any]]:
    """The exception ids by case and the payloads expected after the upgrade."""
    for n, key in enumerate(_KEYS):
        await _execute(
            "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence)"
            " VALUES (:name, :ident, :key, :path, 1, false, false, 0)",
            name=key,
            key=key,
            ident=f"mro-{n}",
            path=f"mro-{n}",
        )
    await _execute(
        "INSERT INTO users (login, email, display_name) VALUES (:login, :email, :login)",
        login=_USER,
        email=f"{_USER}@example.com",
    )
    await _execute("INSERT INTO trackers (name) VALUES (:a), (:b)", a=_TRACKER, b=_OTHER_TRACKER)
    active = await _id(
        "INSERT INTO issue_priorities (name, position, active) VALUES (:name, 91, true) RETURNING id", name=_ACTIVE
    )
    inactive = await _id(
        "INSERT INTO issue_priorities (name, position, active) VALUES (:name, 92, false) RETURNING id",
        name=_INACTIVE,
    )
    severity = {"type": "object", "properties": {"severity": {"type": "string", "enum": ["low", "high"]}}}
    await _schema("MROA", _TRACKER, "Severity", severity)
    await _schema("MROA", None, "Team", {"type": "object", "properties": {"team": {"type": "string"}}})
    await _schema("MROA", None, "Small", {"type": "object", "maxProperties": 3})
    # A schema of another tracker does not apply to the template's.
    await _schema("MROA", _OTHER_TRACKER, "Bug only", {"type": "object", "properties": {"team": {"type": "integer"}}})

    pattern = await _pattern("MROA", "Daily check", {"team": "ops"})
    other = await _pattern("MROB", "Weekly review", {})
    clean = {"subject": "Close the month", "priority_id": active, "metadata": {"severity": "high"}}
    mixed = {
        "subject": "Kept subject",
        "description": "Kept description",
        "status_id": 1,
        "assigned_to_id": None,
        "estimated_hours": "soon",
        "priority_id": inactive,
        "metadata": {"severity": "urgent", "team": "finance"},
    }
    cases = {
        "clean": await _exception(pattern, 2, "override", clean),
        "mixed": await _exception(pattern, 3, "override", mixed),
        "ghost_priority": await _exception(
            pattern, 4, "override", {"priority_id": 987_654_321, "assigned_to_id": "7", "estimated_hours": "2.5"}
        ),
        "whole_metadata": await _exception(pattern, 5, "override", {"metadata": {"a": 1, "b": 2, "c": 3}}),
        "not_an_object": await _exception(pattern, 6, "override", ["subject"]),
        "no_schemas": await _exception(other, 2, "override", {"metadata": {"anything": [1]}, "estimated_hours": 1e9}),
        "skip": await _exception(pattern, 7, "skip", None),
    }
    expected = {
        "clean": clean,
        "mixed": {"subject": "Kept subject", "description": "Kept description", "metadata": {"team": "finance"}},
        "ghost_priority": {"estimated_hours": "2.5"},
        "whole_metadata": {},
        "not_an_object": {},
        "no_schemas": {"metadata": {"anything": [1]}},
        "skip": None,
    }
    return cases, expected


async def _payloads(ids: dict[str, int]) -> dict[str, Any]:
    rows = await _execute(
        "SELECT id, override_payload FROM recurrence_exceptions WHERE id = ANY(:ids)", ids=list(ids.values())
    )
    by_id = dict(rows)
    return {case: by_id[exc_id] for case, exc_id in ids.items()}


async def _audits() -> dict[int, list[dict]]:
    rows = await _execute(
        "SELECT resource_id, user_id, resource_type, details FROM security_audit_logs"
        " WHERE event_type = :event AND project_id IN (SELECT id FROM projects WHERE key = ANY(:keys))",
        event=_EVENT,
        keys=list(_KEYS),
    )
    out: dict[int, list[dict]] = {}
    for resource_id, user_id, resource_type, details in rows:
        assert user_id is None and resource_type == "recurrence_exception"
        out.setdefault(resource_id, []).append(details)
    return out


async def test_old_overrides_are_checked_again_and_each_change_audited() -> None:
    await _cleanup()
    _alembic("downgrade", "0135")
    try:
        ids, expected = await _seed()
        _alembic("upgrade", "0136")
        assert await _payloads(ids) == expected

        audits = await _audits()
        changed = {"mixed", "ghost_priority", "whole_metadata", "not_an_object", "no_schemas"}
        assert set(audits) == {ids[case] for case in changed}
        mixed = audits[ids["mixed"]][0]
        assert sorted(mixed["dropped"]) == sorted(
            ["status_id", "assigned_to_id", "estimated_hours", "priority_id", "metadata.severity"]
        )
        assert mixed["migration"] == "0136" and mixed["reason"]
        assert mixed["occurrence_at"].startswith("2026-01-03")
        # Field names only, never the values.
        assert "urgent" not in json.dumps(mixed) and "soon" not in json.dumps(mixed)
        assert sorted(audits[ids["ghost_priority"]][0]["dropped"]) == ["assigned_to_id", "priority_id"]
        assert audits[ids["whole_metadata"]][0]["dropped"] == ["metadata"]
        assert audits[ids["no_schemas"]][0]["dropped"] == ["estimated_hours"]

        # The downgrade changes nothing; upgrading again finds nothing more to drop.
        _alembic("downgrade", "0135")
        assert await _payloads(ids) == expected
        _alembic("upgrade", "0136")
        assert await _payloads(ids) == expected
        assert {key: len(rows) for key, rows in (await _audits()).items()} == {ids[case]: 1 for case in changed}
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
