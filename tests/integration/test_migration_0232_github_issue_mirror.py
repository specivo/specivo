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
_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0232_github_issue_mirror.py"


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


def _project(connection: Connection, key: str) -> int:
    return connection.scalar(
        text(
            "INSERT INTO projects (name, identifier, key, path, is_public, status, issue_sequence, settings) "
            "VALUES (:name, :ident, :k, :p, false, 1, 0, '{}'::jsonb) RETURNING id"
        ),
        {"name": key, "ident": key.lower(), "k": key, "p": key.lower()},
    )


def _git_membership(connection: Connection, git_id: int, project_id: int, system_keys: tuple[str, ...]) -> int:
    member_id = connection.scalar(
        text("INSERT INTO members (user_id, project_id) VALUES (:u, :p) RETURNING id"), {"u": git_id, "p": project_id}
    )
    connection.execute(
        text("INSERT INTO member_roles (member_id, role_id) SELECT :m, id FROM roles WHERE system_key = ANY(:keys)"),
        {"m": member_id, "keys": list(system_keys)},
    )
    return member_id


def _seed_mirror_data(connection: Connection) -> dict[str, int]:
    """Rows the new schema holds at head: what the downgrade must clean up or end."""
    git_id = connection.scalar(text("SELECT id FROM users WHERE login = '$git'"))
    both, only_mirror = _project(connection, "GHMDA"), _project(connection, "GHMDB")
    integration_id = connection.scalar(
        text(
            "INSERT INTO repository_integrations (public_id, project_id, provider, repo_full_name, repo_url, "
            "secret_encrypted, scope, settings, is_active) VALUES (gen_random_uuid(), :p, 'github', "
            "'example-org/gadgets', 'https://forge.example.com/example-org/gadgets', 'x', 'project', '{}'::jsonb, "
            "true) RETURNING id"
        ),
        {"p": both},
    )
    connection.execute(
        text(
            "INSERT INTO mirrored_issues (project_id, integration_id, provider, host, external_id, external_number, "
            "repo_full_name) VALUES (:p, :i, 'github', 'forge.example.com', '501', 7, 'example-org/gadgets')"
        ),
        {"p": both, "i": integration_id},
    )
    kept = _git_membership(connection, git_id, both, ("automation", "issue_mirror"))
    dropped = _git_membership(connection, git_id, only_mirror, ("issue_mirror",))
    connection.execute(
        text(
            "INSERT INTO notifications (user_id, kind, reason, project_id, group_key) "
            "VALUES (:u, 'new_issue', 'mirrored', :p, 'ghm-migration')"
        ),
        {"u": git_id, "p": both},
    )
    connection.execute(
        text(
            "INSERT INTO repository_deliveries (integration_id, delivery_id, provider, event, status, payload, "
            "received_at) VALUES (:i, 'waiting-issue', 'github', 'issues', 'accepted', '{\"a\": 1}'::jsonb, "
            "'2026-12-25 10:00:00+00')"
        ),
        {"i": integration_id},
    )
    return {"kept": kept, "dropped": dropped, "integration": integration_id}


def _assert_cleaned(connection: Connection, seeded: dict[str, int]) -> None:
    roles = connection.execute(
        text("SELECT r.system_key FROM member_roles mr JOIN roles r ON r.id = mr.role_id WHERE mr.member_id = :m"),
        {"m": seeded["kept"]},
    ).scalars()
    assert list(roles) == ["automation"]
    assert connection.scalar(text("SELECT count(*) FROM members WHERE id = :m"), {"m": seeded["dropped"]}) == 0
    assert connection.scalar(text("SELECT count(*) FROM notifications WHERE kind = 'new_issue'")) == 0
    delivery = connection.execute(
        text("SELECT status, payload, processed_at FROM repository_deliveries WHERE delivery_id = 'waiting-issue'")
    ).one()
    assert (delivery.status, delivery.payload) == ("ignored", None) and delivery.processed_at is not None


def _exercise(connection: Connection) -> None:
    migration = run_path(str(_MIGRATION))
    # Its table hangs on mirrored_issues.
    comments = run_path(str(_MIGRATION.with_name("0242_mirrored_comments.py")))
    with Operations.context(MigrationContext.configure(connection)):
        seeded = _seed_mirror_data(connection)
        comments["downgrade"]()
        # A later revision adds this role; its own downgrade removes it before this one runs.
        connection.execute(text("DELETE FROM roles WHERE system_key = 'conversation_bot'"))
        migration["downgrade"]()
        _assert_cleaned(connection, seeded)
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
        comments["upgrade"]()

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
    # The ended issues delivery stays ended; the membership left by the downgrade is kept as it was.
    assert connection.scalar(text("SELECT status FROM repository_deliveries WHERE delivery_id = 'waiting-issue'")) == (
        "ignored"
    )


async def test_github_issue_mirror_upgrade_and_downgrade(db_session):
    connection = await db_session.connection()
    await connection.run_sync(_exercise)
