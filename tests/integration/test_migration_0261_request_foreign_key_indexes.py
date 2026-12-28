"""The indexes of the foreign keys of client requests (0261) go and come back."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]
_VERSION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0261_request_foreign_key_indexes.py"
_NAMES = {"ix_requests_thread_id", "ix_requests_requester_speaker_id"}


def _present(connection: Connection) -> set[str]:
    rows = connection.execute(
        text("SELECT indexname FROM pg_indexes WHERE schemaname = 'conv' AND tablename = 'requests'")
    )
    return _NAMES & set(rows.scalars())


def _exercise(connection: Connection) -> None:
    migration = run_path(str(_VERSION))
    assert _present(connection) == _NAMES
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        assert _present(connection) == set()
        migration["upgrade"]()
    assert _present(connection) == _NAMES


async def test_the_indexes_go_and_come_back(db_session: AsyncSession) -> None:
    await db_session.run_sync(lambda session: _exercise(session.connection()))
