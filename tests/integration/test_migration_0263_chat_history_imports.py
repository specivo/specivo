"""The import tables and the origin of a batch (0263) come and go; what was stored stays."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from httpx import AsyncClient
from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.integration.history_world import connected, imported, passages, said
from tests.integration.ingest_world import build_ingest_world, prepare

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]
_VERSION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0263_chat_history_imports.py"


def _present(connection: Connection) -> tuple[int, int]:
    tables = connection.scalar(
        text("SELECT count(*) FROM information_schema.tables WHERE table_name LIKE 'history_import%'")
    )
    columns = connection.scalar(
        text(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'conv' AND (table_name, column_name)"
            " IN (('ingest_batches', 'origin'), ('ingest_batches', 'imported_by_id'),"
            " ('message_keys', 'imported'), ('message_keys', 'marked'), ('identities', 'recorded_since'))"
        )
    )
    return int(tables or 0), int(columns or 0)


def _down_and_up(connection: Connection) -> None:
    migration = run_path(str(_VERSION))
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        assert _present(connection) == (0, 0)
        migration["upgrade"]()
    assert _present(connection) == (2, 5)


async def test_the_tables_and_columns_come_and_go(client: AsyncClient, db_session: AsyncSession) -> None:
    world = await build_ingest_world(db_session, "MCH")
    await prepare(db_session)
    source = await connected(client, world)
    await imported(client, world, source, said(1), said(2))
    await db_session.run_sync(lambda session: _down_and_up(session.connection()))
    db_session.expire_all()
    assert len(await passages(db_session, source)) == 2
    # Batches from before the upgrade came from a source, also in the partitions there are.
    origins = await db_session.scalars(text("SELECT origin FROM conv.ingest_batches"))
    assert set(origins) == {"source"}
    with pytest.raises(IntegrityError, match="ck_history_imports_state"):
        async with db_session.begin_nested():
            await db_session.execute(
                text(
                    "INSERT INTO conv.history_imports (conversation_id, entries, state)"
                    " SELECT id, 1, 'maybe' FROM conv.conversations LIMIT 1"
                )
            )
