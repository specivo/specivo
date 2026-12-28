"""Requests (0253): the way down removes them and leaves the chat, the way up brings back an empty table."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]
_VERSION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0253_chat_requests.py"
_PROJECT = 9_253_000


def _exercise(connection: Connection) -> None:
    migration = run_path(str(_VERSION))
    chat = connection.execute(
        text(
            "INSERT INTO conv.conversations (project_id, kind, number, lock_version, title)"
            " VALUES (:p, 'chat', 1, 1, 'Harbour') RETURNING id"
        ),
        {"p": _PROJECT},
    ).scalar_one()
    insert = text(
        "INSERT INTO conv.requests (conversation_id, project_id, first_number, last_number, opened_at, last_at,"
        " waiting_since, due_at, lock_version) VALUES (:c, :p, 1, 2, now(), now(), now(), now(), 1)"
    )
    connection.execute(insert, {"c": chat, "p": _PROJECT})
    count = text("SELECT count(*) FROM conv.requests WHERE project_id = :p")
    with Operations.context(MigrationContext.configure(connection)):
        connection.execute(text("DROP TABLE conv.request_suggestions"))  # 0262 brings it, and goes first
        migration["downgrade"]()
        assert connection.execute(text("SELECT to_regclass('conv.requests')")).scalar_one() is None
        migration["upgrade"]()
    assert connection.execute(count, {"p": _PROJECT}).scalar_one() == 0
    connection.execute(insert, {"c": chat, "p": _PROJECT})
    assert connection.execute(count, {"p": _PROJECT}).scalar_one() == 1
    connection.execute(text("DELETE FROM conv.conversations WHERE id = :c"), {"c": chat})
    assert connection.execute(count, {"p": _PROJECT}).scalar_one() == 0


async def test_up_and_down(db_session: AsyncSession) -> None:
    await db_session.run_sync(lambda session: _exercise(session.connection()))
