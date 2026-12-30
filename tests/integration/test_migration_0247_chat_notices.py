"""Chat notices (0247): a chat survives the way up and down, and nobody counts as told afterwards."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]
_VERSION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0247_chat_notices.py"
_PROJECT = 9_247_000


def _run(connection: Connection, sql: str) -> list[tuple]:
    result = connection.execute(text(sql), {"p": _PROJECT} if ":p" in sql else {})
    return [tuple(row) for row in result.all()] if result.returns_rows else []


def _exercise(connection: Connection) -> None:
    migration = run_path(str(_VERSION))
    _run(connection, "INSERT INTO conv.notice_texts (language, version, text) VALUES ('en', 1, 'We record.')")
    _run(
        connection,
        "INSERT INTO conv.conversations (project_id, kind, number, lock_version, title, notice_language,"
        " notice_version, notice_posted_at, notice_external_id, first_notice_at, notice_pinned)"
        " VALUES (:p, 'chat', 1, 1, 'Harbour', 'en', 1, now(), 'n1', now(), true)",
    )
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        assert _run(connection, "SELECT title FROM conv.conversations WHERE project_id = :p") == [("Harbour",)]
        assert _run(connection, "SELECT to_regclass('conv.notice_texts')") == [(None,)]
        migration["upgrade"]()
    told = "SELECT title, notice_version, first_notice_at, notice_pinned FROM conv.conversations WHERE project_id = :p"
    assert _run(connection, told) == [("Harbour", None, None, False)]
    assert _run(connection, "SELECT count(*) FROM conv.notice_texts") == [(0,)]


async def test_a_chat_survives_and_was_told_nothing(db_session: AsyncSession) -> None:
    await db_session.run_sync(lambda session: _exercise(session.connection()))
