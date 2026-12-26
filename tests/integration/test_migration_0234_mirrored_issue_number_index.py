"""Check migration 0234 (the forge number index of mirrored issues) both ways, inside the test's transaction.

``serial``: dropping the index locks ``mirrored_issues`` for the rest of the
test, and every worker shares the test database.
"""

from __future__ import annotations

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

INDEX = "ix_mirrored_issues_external_number"
_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0234_mirrored_issue_number_index.py"


def _index_definition(connection: Connection) -> str | None:
    return connection.execute(
        text("SELECT indexdef FROM pg_indexes WHERE tablename = 'mirrored_issues' AND indexname = :name"),
        {"name": INDEX},
    ).scalar_one_or_none()


def _down_and_up(connection: Connection) -> tuple[str | None, str | None]:
    migration = run_path(str(_MIGRATION))
    assert migration["down_revision"] == "0233"
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        dropped = _index_definition(connection)
        migration["upgrade"]()
    return dropped, _index_definition(connection)


async def test_migration_drops_and_creates_the_partial_index(db_session) -> None:
    connection = await db_session.connection()
    dropped, created = await connection.run_sync(_down_and_up)
    assert dropped is None
    assert created is not None
    assert "(external_number)" in created
    assert "WHERE (issue_id IS NOT NULL)" in created
