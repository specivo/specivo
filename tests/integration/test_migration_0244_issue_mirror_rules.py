"""The migration for the mirror's rules takes them out of real rows on the way down, and changes nothing up.

Runs inside the test's transaction on the real schema (already at head).
"""

import json
from pathlib import Path
from runpy import run_path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text

pytestmark = [pytest.mark.integration, pytest.mark.serial]
_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0244_issue_mirror_rules.py"

_KEPT = {"version": 1, "enabled": True, "tracker_id": 3, "comments": False}
_RULES = {"rules": [{"source": "label"}], "filters": {"skip_bots": True}, "milestones": True}


def _integration(connection: Connection, project_id: int, name: str, settings: dict[str, Any]) -> int:
    return connection.scalar(
        text(
            "INSERT INTO repository_integrations (public_id, project_id, provider, repo_full_name, repo_url, "
            "secret_encrypted, scope, settings, is_active) VALUES (gen_random_uuid(), :p, 'github', :n, "
            ":u, 'x', 'project', CAST(:s AS jsonb), true) RETURNING id"
        ),
        {"p": project_id, "n": name, "u": f"https://forge.example.com/{name}", "s": json.dumps(settings)},
    )


def _link(connection: Connection, project_id: int, external_id: str, applied: dict[str, Any]) -> None:
    connection.execute(
        text(
            "INSERT INTO mirrored_issues (project_id, provider, host, external_id, external_number, repo_full_name, "
            "link_state, applied) VALUES (:p, 'github', 'forge.example.com', :e, 7, 'acme/one', 'linked', "
            "CAST(:a AS jsonb))"
        ),
        {"p": project_id, "e": external_id, "a": json.dumps(applied)},
    )


def _exercise(connection: Connection) -> None:
    migration = run_path(str(_MIGRATION))
    project_id = connection.scalar(
        text(
            "INSERT INTO projects (name, identifier, key, path, is_public, status, issue_sequence, settings) "
            "VALUES ('Mirror rules', 'ghmrul', 'GHMRU', 'ghmrul', false, 1, 0, '{}'::jsonb) RETURNING id"
        )
    )
    other = {"commands_enabled": True}
    rows = {
        _integration(connection, project_id, "acme/one", {**other, "issue_mirror": {**_KEPT, **_RULES}}): {
            **other,
            "issue_mirror": _KEPT,
        },
        _integration(connection, project_id, "acme/two", {**other, "issue_mirror": None}): {
            **other,
            "issue_mirror": None,
        },
        _integration(connection, project_id, "acme/three", other): other,
    }
    texts = {"subject": "a", "description": "b"}
    _link(
        connection,
        project_id,
        "7",
        {
            "taken": {**texts, "tracker": "c", "status": "d"},
            "latest": {**texts, "version": "e"},
            "seen": {"labels": []},
            "tags": [1],
            "bot": True,
            "private": True,
            "moved_at": "x",
        },
    )
    _link(connection, project_id, "8", {"marks": {"1": "deleted_on_forge"}})
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        for integration_id, expected in rows.items():
            stored = connection.scalar(
                text("SELECT settings FROM repository_integrations WHERE id = :i"), {"i": integration_id}
            )
            assert stored == expected
        applied = dict(
            connection.execute(
                text("SELECT external_id, applied FROM mirrored_issues WHERE project_id = :p"), {"p": project_id}
            )
            .tuples()
            .all()
        )
        assert applied["7"] == {"taken": texts, "latest": texts, "moved_at": "x"}
        assert applied["8"] == {"marks": {"1": "deleted_on_forge"}}
        migration["upgrade"]()


async def test_the_downgrade_leaves_what_the_older_code_reads(db_session):
    connection = await db_session.connection()
    await connection.run_sync(_exercise)
