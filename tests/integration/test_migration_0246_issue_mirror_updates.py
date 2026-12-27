"""The migration for later changes of mirrored issues upgrades real rows and undoes cleanly.

Runs inside the test's transaction on the real schema (already at head): a
downgrade, then an upgrade again; the rollback undoes both.
"""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text

pytestmark = [pytest.mark.integration, pytest.mark.serial]
_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0246_issue_mirror_updates.py"


def _columns(connection: Connection) -> set[str]:
    rows = connection.execute(
        text("SELECT column_name FROM information_schema.columns WHERE table_name = 'repository_integrations'")
    )
    return set(rows.scalars())


def _integration(connection: Connection, project_id: int, name: str, enabled: str) -> int:
    settings = f'{{"issue_mirror": {{"enabled": {enabled}}}}}'
    return connection.scalar(
        text(
            "INSERT INTO repository_integrations (public_id, project_id, provider, repo_full_name, repo_url, "
            "secret_encrypted, scope, settings, is_active) VALUES (gen_random_uuid(), :p, 'github', :n, "
            ":u, 'x', 'project', CAST(:s AS jsonb), true) RETURNING id"
        ),
        {
            "p": project_id,
            "n": name,
            "u": f"https://forge.example.com/{name}",
            "s": f'{{"issue_mirror": {{"enabled": {enabled}}}}}',
        },
    )


def _exercise(connection: Connection) -> None:
    migration = run_path(str(_MIGRATION))
    project_id = connection.scalar(
        text(
            "INSERT INTO projects (name, identifier, key, path, is_public, status, issue_sequence, settings) "
            "VALUES ('Mirror updates', 'ghmupd', 'GHMUP', 'ghmupd', false, 1, 0, '{}'::jsonb) RETURNING id"
        )
    )
    audited = _integration(connection, project_id, "acme/one", "true")
    unaudited = _integration(connection, project_id, "acme/two", "true")
    off = _integration(connection, project_id, "acme/three", "false")
    connection.execute(
        text(
            "INSERT INTO security_audit_logs (event_type, resource_type, resource_id, created_at, details) VALUES "
            "('issue_mirror_enabled', 'repository_integration', :i, '2026-12-01 10:00:00+00', '{}'::jsonb), "
            "('issue_mirror_enabled', 'repository_integration', :i, '2026-12-05 10:00:00+00', '{}'::jsonb)"
        ),
        {"i": audited},
    )
    connection.execute(
        text(
            "INSERT INTO mirrored_issues (project_id, integration_id, provider, host, external_id, external_number, "
            "repo_full_name, link_state, applied) VALUES (:p, :i, 'github', 'forge.example.com', '7', 7, 'acme/one', "
            "'transferred', '{\"moved_to\": 1}'::jsonb)"
        ),
        {"p": project_id, "i": audited},
    )
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        row = connection.execute(text("SELECT link_state, applied FROM mirrored_issues WHERE external_id = '7'")).one()
        assert tuple(row) == ("issue_deleted", {})
        assert not {"issue_mirror_since", "external_repo_named_at", "configured_repo_name"} & _columns(connection)
        migration["upgrade"]()
    assert {"issue_mirror_since", "external_repo_named_at", "configured_repo_name"} <= _columns(connection)
    since = {
        row.id: row
        for row in connection.execute(
            text(
                "SELECT id, issue_mirror_since AS at, issue_mirror_since = now() AS is_now "
                "FROM repository_integrations WHERE project_id = :p"
            ),
            {"p": project_id},
        )
    }
    assert since[audited].at.isoformat().startswith("2026-12-05T10:00:00")
    assert since[unaudited].is_now is True
    assert since[off].at is None
    connection.execute(text("UPDATE mirrored_issues SET link_state = 'deleted_on_forge' WHERE external_id = '7'"))


async def test_issue_mirror_updates_upgrade_and_downgrade(db_session):
    connection = await db_session.connection()
    await connection.run_sync(_exercise)
