"""Check the journal source migration with existing rows."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError

pytestmark = [pytest.mark.integration, pytest.mark.serial]
_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0227_journal_source.py"


def _exercise_migration(connection: Connection) -> None:
    migration = run_path(str(_MIGRATION))
    connection.execute(text("CREATE TEMP TABLE journals (id INTEGER PRIMARY KEY) ON COMMIT DROP"))
    connection.execute(text("INSERT INTO pg_temp.journals VALUES (1)"))
    with Operations.context(MigrationContext.configure(connection)):
        migration["upgrade"]()
        connection.execute(text("INSERT INTO pg_temp.journals (id) VALUES (2)"))
        connection.execute(text("INSERT INTO pg_temp.journals (id, source) VALUES (3, 'email')"))
        assert connection.execute(text("SELECT source FROM pg_temp.journals ORDER BY id")).scalars().all() == [
            "web",
            "web",
            "email",
        ]
        with pytest.raises(IntegrityError), connection.begin_nested():
            connection.execute(text("INSERT INTO pg_temp.journals VALUES (4, 'unknown')"))
        migration["downgrade"]()
    assert list(connection.execute(text("SELECT * FROM pg_temp.journals ORDER BY id")).keys()) == ["id"]
    assert connection.execute(text("SELECT id FROM pg_temp.journals ORDER BY id")).scalars().all() == [1, 2, 3]


async def test_journal_source_upgrade_and_downgrade(db_session):
    connection = await db_session.connection()
    await connection.run_sync(_exercise_migration)
