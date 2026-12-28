"""Reminders of requests (0255): down deletes what is about chats and nothing else, up plans the open ones."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]
_VERSION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0255_request_reminders.py"
_PROJECT = 9_255_000


def _exercise(connection: Connection, user_id: int, project_id: int) -> None:
    migration = run_path(str(_VERSION))
    chat = connection.execute(
        text(
            "INSERT INTO conv.conversations (project_id, kind, number, lock_version, title)"
            " VALUES (:p, 'chat', 1, 1, 'Harbour') RETURNING id"
        ),
        {"p": _PROJECT},
    ).scalar_one()
    for number, status in enumerate(("open", "dismissed"), start=1):
        connection.execute(
            text(
                "INSERT INTO conv.requests (conversation_id, project_id, first_number, last_number, opened_at, last_at,"
                " waiting_since, due_at, lock_version, status) VALUES (:c, :p, :n, :n, '2026-12-03', '2026-12-03',"
                " '2026-12-03', '2026-12-04', 1, :s)"
            ),
            {"c": chat, "p": _PROJECT, "n": number, "s": status},
        )
    note = text(
        "INSERT INTO notifications (user_id, project_id, kind, reason, group_key, conversation_id)"
        " VALUES (:u, :p, :k, 'request_overdue', :k, :c)"
    )
    connection.execute(note, {"u": user_id, "p": project_id, "k": "conversation", "c": chat})
    connection.execute(note, {"u": user_id, "p": project_id, "k": "system", "c": None})
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        kinds = connection.execute(text("SELECT kind FROM notifications WHERE user_id = :u"), {"u": user_id})
        assert list(kinds.scalars()) == ["system"]
        migration["upgrade"]()
    planned = connection.execute(
        text("SELECT status, remind_at = due_at FROM conv.requests WHERE project_id = :p ORDER BY first_number"),
        {"p": _PROJECT},
    )
    assert [tuple(row) for row in planned] == [("open", True), ("dismissed", None)]
    connection.execute(note, {"u": user_id, "p": project_id, "k": "conversation", "c": chat})
    with pytest.raises(IntegrityError, match="ck_notifications_one_subject"), connection.begin_nested():
        connection.execute(
            text("UPDATE notifications SET issue_id = 1 WHERE user_id = :u AND conversation_id = :c"),
            {"u": user_id, "c": chat},
        )


async def test_up_and_down_with_rows_present(db_session: AsyncSession) -> None:
    user = UserFactory.build(login="mig0255")
    project = ProjectFactory.build(key="MIGR", identifier="migr")
    db_session.add_all([user, project])
    await db_session.flush()
    await db_session.run_sync(lambda session: _exercise(session.connection(), user.id, project.id))
