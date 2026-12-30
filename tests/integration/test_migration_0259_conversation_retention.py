"""The retention columns (0259): what is stored stays, nothing is held or limited, and the way down is clean."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from httpx import AsyncClient
from sqlalchemy import Connection, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.integration.chat_world import build_chat_world, create_chat

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]
_VERSION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0259_conversation_retention.py"
_COLUMNS = "('conversation_retention_days', 'legal_hold', 'retention_floor')"


def _down_and_up(connection: Connection) -> None:
    migration = run_path(str(_VERSION))
    before = connection.scalar(text("SELECT count(*) FROM conv.conversations"))
    assert before
    present = text(
        "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'conv'"
        f" AND table_name = 'conversations' AND column_name IN {_COLUMNS}"
    )
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        assert connection.scalar(present) == 0
        assert connection.scalar(text("SELECT to_regclass('conv.ix_message_keys_conversation_passage')")) is None
        migration["upgrade"]()
    assert connection.scalar(present) == 3
    limited = "legal_hold OR retention_floor IS NOT NULL OR conversation_retention_days IS NOT NULL"
    assert connection.scalar(text(f"SELECT count(*) FROM conv.conversations WHERE {limited}")) == 0
    assert connection.scalar(text("SELECT count(*) FROM conv.conversations")) == before


async def test_the_columns_come_and_go(client: AsyncClient, db_session: AsyncSession) -> None:
    world = await build_chat_world(db_session, "MCR")
    await create_chat(client, world)
    await db_session.run_sync(lambda session: _down_and_up(session.connection()))
    with pytest.raises(IntegrityError, match="ck_conversations_retention_days"):
        async with db_session.begin_nested():
            await db_session.execute(text("UPDATE conv.conversations SET conversation_retention_days = 0"))
