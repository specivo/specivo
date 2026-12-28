"""The search index of conversations (0254): what is stored stays, waits for its index, and the way down is clean."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from httpx import AsyncClient
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.services import conversation_index_backfill
from tests.integration.conversation_search_world import meeting_with, refs
from tests.integration.meeting_world import build_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]
_VERSION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0254_conversation_search.py"


def _down_and_up(connection: Connection) -> None:
    migration = run_path(str(_VERSION))
    before = connection.scalar(text("SELECT count(*) FROM conv.passages"))
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        for table in ("passage_chunks", "passage_embeddings"):
            assert connection.scalar(text("SELECT to_regclass(:name)"), {"name": f"conv.{table}"}) is None
        left = "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
        where = " WHERE n.nspname = 'conv' AND (c.relname LIKE 'passage_chunks%' OR c.relname LIKE 'passage_emb%')"
        assert connection.scalar(text(left + where)) == 0
        migration["upgrade"]()
    assert connection.scalar(text("SELECT count(*) FROM conv.passages")) == before
    waiting = "SELECT count(*) FROM conv.conversations WHERE search_index_version <> 0"
    assert connection.scalar(text(waiting)) == 0


async def test_what_was_said_before_the_upgrade_is_found_after_the_backfill(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    world = await build_world(db_session, "MCS")
    number = await meeting_with(client, world, ("Alex", "The harbour budget"))
    await db_session.run_sync(lambda session: _down_and_up(session.connection()))
    await conversations.ensure_partitions(db_session)
    assert await refs(client, world, "author", "harbour") == set()
    await conversation_index_backfill.run(db_session)
    assert await refs(client, world, "author", "harbour") == {f"meeting:{world.project.key}/{number}#p1"}
