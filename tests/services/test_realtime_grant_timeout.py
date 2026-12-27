"""A blocked grant query times out in PostgreSQL and releases its pooled connection."""

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from specivo.core.statement_timeout import is_statement_timeout
from specivo.realtime import topics

pytestmark = pytest.mark.service


@pytest.mark.parametrize("operation", ["authorise", "reauthorise"])
async def test_grant_read_times_out_on_a_database_lock(db_engine, monkeypatch, operation):
    engine = create_async_engine(db_engine.url, pool_size=1, max_overflow=0)
    authoriser = topics.DatabaseAuthoriser(async_sessionmaker(engine))
    try:
        async with engine.connect() as connection:
            setting_before = await connection.scalar(text("SHOW statement_timeout"))

        async with db_engine.connect() as holder:
            lock_id = await holder.scalar(text("SELECT pg_backend_pid()"))
            lock = text("SELECT pg_advisory_lock(:lock_id)")
            await holder.execute(lock, {"lock_id": lock_id})

            async def blocked(session, *_args):
                await session.execute(lock, {"lock_id": lock_id})

            monkeypatch.setattr(topics, operation, blocked)
            read = getattr(authoriser, operation)
            with pytest.raises(TimeoutError) as error:
                async with asyncio.timeout(7):
                    await read(1, None)
            assert is_statement_timeout(error.value.__cause__)
            assert engine.sync_engine.pool.checkedout() == 0

        async with engine.connect() as connection:
            assert await connection.scalar(text("SHOW statement_timeout")) == setting_before
    finally:
        await engine.dispose()
