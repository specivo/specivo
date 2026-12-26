"""Check the database migration on existing rows without modifying the shared schema."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0226_mail_reply_epoch.py"


def _exercise_epoch_migration(connection: Connection) -> None:
    migration = run_path(str(_MIGRATION))
    # PostgreSQL resolves unqualified table names on this connection to its own
    # temporary table first. No other test or user shares that table.
    connection.execute(text("CREATE TEMP TABLE users (id INTEGER PRIMARY KEY, login TEXT) ON COMMIT DROP"))
    connection.execute(text("INSERT INTO pg_temp.users VALUES (1, 'existing')"))
    with Operations.context(MigrationContext.configure(connection)):
        migration["upgrade"]()
        connection.execute(text("INSERT INTO pg_temp.users (id, login) VALUES (2, 'new')"))
        assert connection.execute(text("SELECT mail_reply_epoch FROM pg_temp.users ORDER BY id")).scalars().all() == [
            0,
            0,
        ]
        connection.execute(text("UPDATE pg_temp.users SET mail_reply_epoch = 1 WHERE id = 1"))

        migration["downgrade"]()
    columns = (
        connection.execute(
            text(
                "SELECT attname FROM pg_attribute WHERE attrelid = 'pg_temp.users'::regclass AND attnum > 0 "
                "AND NOT attisdropped ORDER BY attnum"
            )
        )
        .scalars()
        .all()
    )
    assert columns == ["id", "login"]
    assert connection.execute(text("SELECT login FROM pg_temp.users ORDER BY id")).scalars().all() == [
        "existing",
        "new",
    ]


async def test_mail_reply_epoch_upgrade_and_downgrade(db_session: AsyncSession) -> None:
    connection = await db_session.connection()
    await connection.run_sync(_exercise_epoch_migration)
