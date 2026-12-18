"""A block's ``lock_timeout`` ends with the block, and the admin dashboard leaves the transaction's own one.

``SET LOCAL`` lasts until the transaction ends, a released savepoint keeps it,
and every request of a test runs in the test's one transaction: each check
reads the setting on the test's session before and after.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.lock_timeout import local_lock_timeout
from specivo.services import conversation_partitions
from specivo.services.ai_usage_rollup import rollup_status

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


async def _lock_timeout(db: AsyncSession) -> str:
    return str(await db.scalar(text("SELECT current_setting('lock_timeout')")))


async def test_the_block_runs_with_the_limit_and_the_old_one_comes_back(db_session: AsyncSession) -> None:
    await db_session.execute(text("SELECT set_config('lock_timeout', '7s', true)"))
    async with db_session.begin_nested(), local_lock_timeout(db_session, "200ms"):
        assert await _lock_timeout(db_session) == "200ms"
    # The savepoint was released, which alone would have kept 200ms.
    assert await _lock_timeout(db_session) == "7s"


async def test_the_old_limit_comes_back_when_the_block_raises(db_session: AsyncSession) -> None:
    before = await _lock_timeout(db_session)
    with pytest.raises(LookupError):
        async with local_lock_timeout(db_session, "200ms"):
            raise LookupError("not a database error")
    assert await _lock_timeout(db_session) == before


async def test_a_failed_statement_in_a_savepoint_leaves_a_usable_transaction(db_session: AsyncSession) -> None:
    before = await _lock_timeout(db_session)
    with pytest.raises(DBAPIError, match="division by zero"):
        async with db_session.begin_nested(), local_lock_timeout(db_session, "200ms"):
            await db_session.execute(text("SELECT 1 / 0"))
    assert await _lock_timeout(db_session) == before


async def test_a_failed_statement_without_a_savepoint_is_undone_by_the_rollback(db_engine: AsyncEngine) -> None:
    # Its own connection: the test session's transaction must not be the one that fails.
    async with AsyncSession(db_engine) as session:
        before = await _lock_timeout(session)
        with pytest.raises(DBAPIError, match="division by zero"):
            async with local_lock_timeout(session, "200ms"):
                await session.execute(text("SELECT 1 / 0"))
        await session.rollback()
        assert await _lock_timeout(session) == before


async def test_the_dashboard_reads_leave_the_limit_alone(db_session: AsyncSession) -> None:
    before = await _lock_timeout(db_session)
    await rollup_status(db_session)
    assert await _lock_timeout(db_session) == before
    conversation_partitions.forget_status()
    await conversation_partitions.overview(db_session)
    assert await _lock_timeout(db_session) == before


async def test_the_admin_dashboard_leaves_the_limit_alone(admin_client: AsyncClient, db_session: AsyncSession) -> None:
    before = await _lock_timeout(db_session)
    response = await admin_client.get("/admin/", cookies={"access_token": admin_client.state.token})
    assert response.status_code == 200
    assert await _lock_timeout(db_session) == before
