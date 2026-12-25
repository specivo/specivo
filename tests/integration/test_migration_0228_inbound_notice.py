"""Preserve existing inbound mail and timestamps through the notice migration."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError

pytestmark = [pytest.mark.integration, pytest.mark.serial]
_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0228_inbound_notice.py"


def _exercise_migration(connection: Connection) -> None:
    migration = run_path(str(_MIGRATION))
    connection.execute(
        text("""
        CREATE TEMP TABLE inbound_messages (
            id INTEGER PRIMARY KEY,
            classification VARCHAR(20),
            processed_at TIMESTAMPTZ,
            notice_sent_at TIMESTAMPTZ
        ) ON COMMIT DROP
    """)
    )
    connection.execute(text("INSERT INTO pg_temp.inbound_messages (id) VALUES (1)"))
    with Operations.context(MigrationContext.configure(connection)):
        migration["upgrade"]()
        assert connection.scalar(text("SELECT notice_sent_at FROM pg_temp.inbound_messages WHERE id = 1")) is None
        connection.execute(text("INSERT INTO pg_temp.inbound_messages VALUES (2, 'normal', now(), now())"))
        with pytest.raises(IntegrityError), connection.begin_nested():
            connection.execute(text("INSERT INTO pg_temp.inbound_messages VALUES (3, 'loop', now(), now())"))
        migration["downgrade"]()
    assert connection.scalar(text("SELECT notice_sent_at FROM pg_temp.inbound_messages WHERE id = 2")) is not None
    assert connection.execute(text("SELECT id FROM pg_temp.inbound_messages ORDER BY id")).scalars().all() == [1, 2]


async def test_inbound_notice_upgrade_and_downgrade(db_session):
    connection = await db_session.connection()
    await connection.run_sync(_exercise_migration)
