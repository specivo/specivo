"""Check migration 0235 (the sender index of reply tombstones) both ways, inside the test's transaction.

``serial``: dropping the index locks ``inbound_reply_tombstones`` for the rest
of the test, and every worker shares the test database.
"""

from __future__ import annotations

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

INDEX = "ix_inbound_reply_tombstones_sender_user_id"
_MIGRATION = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0235_inbound_reply_tombstone_sender_index.py"
)


def _index_definition(connection: Connection) -> str | None:
    return connection.execute(
        text("SELECT indexdef FROM pg_indexes WHERE tablename = 'inbound_reply_tombstones' AND indexname = :name"),
        {"name": INDEX},
    ).scalar_one_or_none()


def _down_and_up(connection: Connection) -> tuple[str | None, str | None]:
    migration = run_path(str(_MIGRATION))
    assert migration["down_revision"] == "0234"
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        dropped = _index_definition(connection)
        migration["upgrade"]()
    return dropped, _index_definition(connection)


async def test_migration_drops_and_creates_the_sender_index(db_session) -> None:
    connection = await db_session.connection()
    dropped, created = await connection.run_sync(_down_and_up)
    assert dropped is None
    assert created is not None
    assert created.endswith("USING btree (sender_user_id)")
