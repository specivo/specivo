"""Suggestions about requests (0262): down removes them and leaves the requests, up brings a new table."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]
_VERSION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0262_request_suggestions.py"
_PROJECT = 9_262_000


def _exercise(connection: Connection) -> None:
    migration = run_path(str(_VERSION))
    chat = connection.execute(
        text(
            "INSERT INTO conv.conversations (project_id, kind, number, lock_version, title)"
            " VALUES (:p, 'chat', 1, 1, 'Harbour') RETURNING id"
        ),
        {"p": _PROJECT},
    ).scalar_one()
    request = connection.execute(
        text(
            "INSERT INTO conv.requests (conversation_id, project_id, first_number, last_number, opened_at, last_at,"
            " waiting_since, due_at, lock_version) VALUES (:c, :p, 1, 2, now(), now(), now(), now(), 1) RETURNING id"
        ),
        {"c": chat, "p": _PROJECT},
    ).scalar_one()
    insert = text(
        "INSERT INTO conv.request_suggestions (conversation_id, kind, passage_numbers, last_at, status, request_id,"
        " origin, proposed_autonomous) VALUES (:c, 'no_reply_needed', '{1,2}', now(), 'proposed', :r, 'llm', true)"
    )
    connection.execute(insert, {"c": chat, "r": request})
    count = text("SELECT count(*) FROM conv.request_suggestions WHERE conversation_id = :c")
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        assert connection.execute(text("SELECT to_regclass('conv.request_suggestions')")).scalar_one() is None
        assert connection.execute(text("SELECT id FROM conv.requests WHERE id = :r"), {"r": request}).scalar_one()
        migration["upgrade"]()
    assert connection.execute(count, {"c": chat}).scalar_one() == 0
    connection.execute(insert, {"c": chat, "r": request})
    assert connection.execute(count, {"c": chat}).scalar_one() == 1
    connection.execute(text("DELETE FROM conv.requests WHERE id = :r"), {"r": request})
    assert connection.execute(count, {"c": chat}).scalar_one() == 0


async def test_up_and_down(db_session: AsyncSession) -> None:
    await db_session.run_sync(lambda session: _exercise(session.connection()))
