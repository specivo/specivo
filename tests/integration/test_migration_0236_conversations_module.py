"""The conversations module (0236) and chat columns (0237) upgrade real rows and undo cleanly.

Runs inside the test's transaction on the real schema (already at head): a
downgrade, then an upgrade again; the rollback undoes both.
"""

import json
from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text

pytestmark = [pytest.mark.integration, pytest.mark.serial]
_VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"

_ROLES = {
    "Mig reader": (0, None, ["view_issues"]),
    "Mig host": (0, None, ["view_issues", "manage_meetings"]),
    "Mig wiki only": (0, None, ["view_wiki"]),
    "Mig boss": (0, None, ["*"]),
}


def _seed(connection: Connection) -> tuple[int, int]:
    for name, (builtin, key, permissions) in _ROLES.items():
        connection.execute(
            text(
                "INSERT INTO roles (name, position, assignable, builtin, system_key, permissions, issues_visibility, "
                "users_visibility, time_entries_visibility, settings) VALUES (:n, 90, true, :b, :k, "
                "CAST(:p AS jsonb), 'default', 'members_of_visible_projects', 'own', '{}'::jsonb)"
            ),
            {"n": name, "b": builtin, "k": key, "p": json.dumps(permissions)},
        )
    project_id = connection.scalar(
        text(
            "INSERT INTO projects (name, identifier, key, path, is_public, status, issue_sequence, settings) "
            "VALUES ('Migration chat', 'cvmig', 'CVMIG', 'cvmig', false, 1, 0, '{}'::jsonb) RETURNING id"
        )
    )
    user_id = connection.scalar(text("SELECT id FROM users WHERE login = '$git'"))
    member_id = connection.scalar(
        text("INSERT INTO members (user_id, project_id) VALUES (:u, :p) RETURNING id"),
        {"u": user_id, "p": project_id},
    )
    return project_id, member_id


def _permissions(connection: Connection) -> dict[str, list[str]]:
    rows = connection.execute(text("SELECT name, permissions FROM roles WHERE name LIKE 'Mig %'"))
    return {name: permissions for name, permissions in rows.all()}


def _bot(connection: Connection) -> list[tuple[str, list[str]]]:
    rows = connection.execute(text("SELECT name, permissions FROM roles WHERE system_key = 'conversation_bot'"))
    return [(name, permissions) for name, permissions in rows.all()]


def _module(connection: Connection, project_id: int) -> int:
    return connection.scalar(
        text("SELECT count(*) FROM enabled_modules WHERE project_id = :p AND name = 'conversations'"),
        {"p": project_id},
    )


def _left(connection: Connection) -> int:
    return connection.scalar(text("SELECT count(*) FROM roles WHERE permissions::text LIKE '%\\_conversations%'"))


def _exercise_module(connection: Connection) -> None:
    migration = run_path(str(_VERSIONS / "0236_conversations_module.py"))
    with Operations.context(MigrationContext.configure(connection)):
        project_id, member_id = _seed(connection)
        connection.execute(
            text("INSERT INTO member_roles (member_id, role_id) SELECT :m, id FROM roles WHERE system_key = :k"),
            {"m": member_id, "k": "conversation_bot"},
        )
        migration["downgrade"]()
        assert _permissions(connection) == {name: row[2] for name, row in _ROLES.items()}
        assert _bot(connection) == [] and _left(connection) == 0 and _module(connection, project_id) == 0
        assert connection.scalar(text("SELECT count(*) FROM members WHERE id = :m"), {"m": member_id}) == 0

        migration["upgrade"]()
        assert _permissions(connection) == {
            "Mig reader": ["view_issues", "view_conversations"],
            "Mig host": ["view_issues", "manage_meetings", "view_conversations", "manage_conversations"],
            "Mig wiki only": ["view_wiki"],
            "Mig boss": ["*"],
        }
        assert _bot(connection) == [("Conversation bot", ["ingest_conversations"])]
        assert _module(connection, project_id) == 1
        system = connection.execute(
            text(
                "SELECT permissions::text FROM roles WHERE system_key IN ('automation', 'issue_mirror') OR builtin > 0"
            )
        ).scalars()
        assert not any("conversations" in permissions for permissions in system)

        # A role somebody already called that keeps its name.
        migration["downgrade"]()
        connection.execute(text("UPDATE roles SET name = 'conversation BOT' WHERE name = 'Mig wiki only'"))
        migration["upgrade"]()
        assert _bot(connection) == [("Conversation bot (system)", ["ingest_conversations"])]


def _columns(connection: Connection) -> set[tuple[str, str]]:
    rows = connection.execute(
        text(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'conv' "
            "AND column_name IN ('thread_id', 'client_id')"
        )
    )
    return {(table, column) for table, column in rows.all() if table in ("passages", "conversations")}


def _index(connection: Connection) -> str | None:
    return connection.scalar(text("SELECT to_regclass('conv.ix_passages_conversation_occurred')::text"))


def _exercise_columns(connection: Connection) -> None:
    migration = run_path(str(_VERSIONS / "0237_chat_passage_threads.py"))
    both = {("passages", "thread_id"), ("conversations", "client_id")}
    with Operations.context(MigrationContext.configure(connection)):
        chat_id = connection.scalar(
            text(
                "INSERT INTO conv.conversations (project_id, kind, number, lock_version) "
                "VALUES (765432, 'meeting', 1, 1) RETURNING id"
            )
        )
        connection.execute(
            text(
                "INSERT INTO conv.passages (kind, id, conversation_id, project_id, number, position, occurred_at, "
                "text_origin, text, lock_version) VALUES ('meeting', gen_random_uuid(), :c, 765432, 1, 1, now(), "
                "'typed', 'Hello', 1)"
            ),
            {"c": chat_id},
        )
        assert _columns(connection) == both and _index(connection)
        migration["downgrade"]()
        assert _columns(connection) == set() and _index(connection) is None
        migration["upgrade"]()
        assert _columns(connection) == both and _index(connection)
        kept = connection.execute(
            text("SELECT text, thread_id FROM conv.passages WHERE conversation_id = :c"), {"c": chat_id}
        )
        assert kept.all() == [("Hello", None)]


async def test_the_module_permissions_and_bot_role_upgrade_and_downgrade(db_session) -> None:
    await (await db_session.connection()).run_sync(_exercise_module)


async def test_the_chat_columns_upgrade_and_downgrade_with_rows(db_session) -> None:
    await (await db_session.connection()).run_sync(_exercise_columns)
