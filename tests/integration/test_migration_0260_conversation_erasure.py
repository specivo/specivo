"""The erasure tables (0260) come and go, and what is stored stays."""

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
_VERSION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0260_conversation_erasure.py"
_TABLES = "('erasure_requests', 'erasure_conversations', 'erasure_blocks')"


def _down_and_up(connection: Connection) -> None:
    migration = run_path(str(_VERSION))
    before = connection.scalar(text("SELECT count(*) FROM conv.conversations"))
    assert before
    present = text(
        f"SELECT count(*) FROM information_schema.tables WHERE table_schema = 'conv' AND table_name IN {_TABLES}"
    )
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        assert connection.scalar(present) == 0
        migration["upgrade"]()
    assert connection.scalar(present) == 3
    assert connection.scalar(text("SELECT count(*) FROM conv.conversations")) == before


async def test_the_tables_come_and_go(client: AsyncClient, db_session: AsyncSession) -> None:
    world = await build_chat_world(db_session, "MCE")
    await create_chat(client, world)
    await db_session.run_sync(lambda session: _down_and_up(session.connection()))
    with pytest.raises(IntegrityError, match="ck_erasure_requests_status"):
        async with db_session.begin_nested():
            await db_session.execute(
                text("INSERT INTO conv.erasure_requests (subject, status) VALUES ('{}'::jsonb, 'maybe')")
            )
