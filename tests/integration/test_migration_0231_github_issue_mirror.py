"""The GitHub issue mirror migration upgrades real rows and undoes cleanly.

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
_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0231_github_issue_mirror.py"


def _columns(connection: Connection, table: str) -> set[str]:
    rows = connection.execute(
        text("SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = :t"),
        {"t": table},
    )
    return set(rows.scalars().all())


def _exists(connection: Connection, name: str) -> bool:
    return connection.scalar(text("SELECT to_regclass(:n) IS NOT NULL"), {"n": f"public.{name}"}) is True


def _seed(connection: Connection) -> tuple[int, int]:
    project_id = connection.scalar(
        text(
            "INSERT INTO projects (name, identifier, key, path, is_public, status, issue_sequence, settings) "
            "VALUES ('Migration mirror', 'ghmmig', 'GHMMG', 'ghmmig', false, 1, 0, '{}'::jsonb) RETURNING id"
        )
    )
    integration_id = connection.scalar(
        text(
            "INSERT INTO repository_integrations (public_id, project_id, provider, repo_full_name, repo_url, "
            "secret_encrypted, scope, settings, is_active) VALUES (gen_random_uuid(), :p, 'github', "
            "'example-org/widgets', 'https://forge.example.com/example-org/widgets', 'x', 'project', '{}'::jsonb, "
            "true) RETURNING id"
        ),
        {"p": project_id},
    )
    for delivery, status in (("waiting", "accepted"), ("done", "processed")):
        connection.execute(
            text(
                "INSERT INTO repository_deliveries (integration_id, delivery_id, provider, event, status, "
                "received_at) VALUES (:i, :d, 'github', 'push', :s, '2026-12-25 10:00:00+00')"
            ),
            {"i": integration_id, "d": delivery, "s": status},
        )
    return project_id, integration_id


def _exercise(connection: Connection) -> None:
    migration = run_path(str(_MIGRATION))
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        assert not _exists(connection, "mirrored_issues")
        assert "attempts" not in _columns(connection, "repository_deliveries")
        assert "external_repo_id" not in _columns(connection, "repository_integrations")
        assert connection.scalar(text("SELECT count(*) FROM roles WHERE system_key = 'issue_mirror'")) == 0
        # A role already called "Issue mirror" keeps its name; the system role gets another.
        connection.execute(
            text(
                "INSERT INTO roles (name, position, assignable, builtin, permissions, issues_visibility, "
                "users_visibility, time_entries_visibility, settings) VALUES ('Issue Mirror', 999, true, 0, "
                "'[]'::jsonb, 'default', 'all', 'all', '{}'::jsonb)"
            )
        )
        _project_id, integration_id = _seed(connection)

        migration["upgrade"]()

    assert _exists(connection, "mirrored_issues")
    assert {"attempts", "next_attempt_at", "reason"} <= _columns(connection, "repository_deliveries")
    assert {"external_repo_id", "external_repo_private"} <= _columns(connection, "repository_integrations")
    rows = connection.execute(
        text(
            "SELECT delivery_id, attempts, next_attempt_at - received_at FROM repository_deliveries "
            "WHERE integration_id = :i ORDER BY delivery_id"
        ),
        {"i": integration_id},
    ).all()
    assert [(d, a, wait.total_seconds() if wait else None) for d, a, wait in rows] == [
        ("done", 0, None),
        ("waiting", 0, 300.0),
    ]
    role = connection.execute(
        text("SELECT name, permissions, issues_visibility, assignable FROM roles WHERE system_key = 'issue_mirror'")
    ).one()
    assert (role.name, sorted(role.permissions), role.issues_visibility, role.assignable) == (
        "Issue mirror (system)",
        ["add_issues", "view_issues"],
        "own",
        False,
    )
    assert _exists(connection, "ix_repository_deliveries_accepted_next_attempt")
    assert not _exists(connection, "ix_repository_deliveries_accepted_received")


async def test_github_issue_mirror_upgrade_and_downgrade(db_session):
    connection = await db_session.connection()
    await connection.run_sync(_exercise)
