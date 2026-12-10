"""Migration 0134 takes ``meeting_speaker`` out of every project's people edges, audits it, and puts it back.

Seeded at 0133: a project that ticked meeting speakers with authors (the
value goes, authors stay, in their order), one that ticked meeting speakers
alone (an empty list is left), and one without it (untouched, not audited).
The downgrade adds the value back to the lists the upgrade changed and
audits each restore; the upgrade's audit rows stay.

Runs Alembic in a subprocess against the test database, so it is marked
``serial``. The upgrade always ends at head, even when an assertion fails.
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
_PROJECTS = {
    "MSPA": ["author", "meeting_speaker", "commenter"],
    "MSPB": ["meeting_speaker"],
    "MSPC": ["author"],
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
        "DELETE FROM security_audit_logs WHERE event_type = 'project_people_edges_changed'"
        " AND details ->> 'project_key' = ANY(:keys)",
        keys=list(_PROJECTS),
    )
    await _execute("DELETE FROM projects WHERE key = ANY(:keys)", keys=list(_PROJECTS))


async def _seed() -> None:
    for key, values in _PROJECTS.items():
        await _execute(
            "INSERT INTO projects (name, identifier, key, path, status, is_public, inherit_members, issue_sequence,"
            " settings) VALUES (:name, :ident, :key, :path, 1, false, false, 0, CAST(:settings AS jsonb))",
            name=key,
            ident=key.lower(),
            key=key,
            path=key.lower(),
            settings=json.dumps({"graph_people_edges": values, "other": 1}),
        )


async def _lists() -> dict[str, list[str]]:
    rows = await _execute("SELECT key, settings FROM projects WHERE key = ANY(:keys)", keys=list(_PROJECTS))
    for _key, settings in rows:
        assert settings["other"] == 1
    return {key: settings["graph_people_edges"] for key, settings in rows}


async def _audits(step: str = "upgrade") -> dict[str, dict]:
    rows = await _execute(
        "SELECT details, user_id, resource_type, project_id FROM security_audit_logs"
        " WHERE event_type = 'project_people_edges_changed' AND details ->> 'project_key' = ANY(:keys)"
        " AND details ->> 'step' = :step",
        keys=list(_PROJECTS),
        step=step,
    )
    out = {}
    for details, user_id, resource_type, project_id in rows:
        assert user_id is None and resource_type == "project" and project_id is not None
        out[details["project_key"]] = details
    return out


async def test_meeting_speakers_are_switched_off_audited_and_restored() -> None:
    await _cleanup()
    _alembic("downgrade", "0133")
    try:
        await _seed()
        _alembic("upgrade", "0134")
        assert await _lists() == {"MSPA": ["author", "commenter"], "MSPB": [], "MSPC": ["author"]}
        audits = await _audits()
        assert set(audits) == {"MSPA", "MSPB"}
        assert audits["MSPA"]["old"] == _PROJECTS["MSPA"] and audits["MSPA"]["new"] == ["author", "commenter"]
        assert audits["MSPB"]["new"] == [] and audits["MSPB"]["migration"] == "0134"
        assert audits["MSPB"]["reason"]

        _alembic("downgrade", "0133")
        # The value comes back at the end of the list; a project without it before stays without it.
        assert await _lists() == {
            "MSPA": ["author", "commenter", "meeting_speaker"],
            "MSPB": ["meeting_speaker"],
            "MSPC": ["author"],
        }
        # The upgrade's rows stay (the log is append-only); each restore is audited in turn.
        assert set(await _audits()) == {"MSPA", "MSPB"}
        restored = await _audits("downgrade")
        assert set(restored) == {"MSPA", "MSPB"}
        assert restored["MSPA"]["old"] == ["author", "commenter"]
        assert restored["MSPA"]["new"] == ["author", "commenter", "meeting_speaker"]
    finally:
        _alembic("upgrade", "head")
        await _cleanup()
