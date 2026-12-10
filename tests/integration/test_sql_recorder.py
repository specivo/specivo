"""The shared SQL statement recorder used by the query-count tests."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.testing.sql_recorder import is_savepoint_statement, recorded_statements

pytestmark = pytest.mark.integration


async def test_it_records_the_statements_run_inside_the_block(db_session: AsyncSession) -> None:
    await db_session.execute(text("SELECT 1 AS before_block"))
    with recorded_statements(db_session) as statements:
        await db_session.execute(text("SELECT 2 AS first"))
        await db_session.execute(text("SELECT 3 AS second"))
    await db_session.execute(text("SELECT 4 AS after_block"))

    assert [s for s in statements if "AS " in s] == ["SELECT 2 AS first", "SELECT 3 AS second"]


async def test_savepoints_are_left_out_by_default(db_session: AsyncSession) -> None:
    with recorded_statements(db_session) as statements:
        nested = await db_session.begin_nested()
        await db_session.execute(text("SELECT 1 AS inside"))
        await nested.rollback()

    assert statements == ["SELECT 1 AS inside"]


async def test_savepoints_are_kept_when_asked_for(db_session: AsyncSession) -> None:
    with recorded_statements(db_session, savepoints=True) as statements:
        nested = await db_session.begin_nested()
        await db_session.execute(text("SELECT 1 AS inside"))
        await nested.rollback()

    assert statements[0].startswith("SAVEPOINT")
    assert "SELECT 1 AS inside" in statements
    assert any(s.startswith("ROLLBACK TO SAVEPOINT") for s in statements)


async def test_it_accepts_an_async_connection_and_a_sync_engine(db_session: AsyncSession) -> None:
    connection = await db_session.connection()
    async_engine = db_session.bind.engine  # type: ignore[union-attr]
    engine = db_session.bind.sync_engine  # type: ignore[union-attr]
    with (
        recorded_statements(connection) as via_connection,
        recorded_statements(async_engine) as via_async_engine,
        recorded_statements(engine) as via_engine,
    ):
        await db_session.execute(text("SELECT 1 AS shared"))

    assert via_connection == via_async_engine == via_engine == ["SELECT 1 AS shared"]


async def test_the_listener_is_removed_when_the_block_raises(db_session: AsyncSession) -> None:
    with pytest.raises(RuntimeError, match="boom"), recorded_statements(db_session) as statements:
        await db_session.execute(text("SELECT 1 AS before_error"))
        raise RuntimeError("boom")
    await db_session.execute(text("SELECT 2 AS after_error"))

    assert statements == ["SELECT 1 AS before_error"]


def test_it_refuses_a_source_it_cannot_resolve() -> None:
    with pytest.raises(TypeError, match="cannot record statements"), recorded_statements(object()):  # type: ignore[arg-type]
        pass


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("SAVEPOINT sa_savepoint_1", True),
        ("  release savepoint sa_savepoint_1", True),
        ("ROLLBACK TO SAVEPOINT sa_savepoint_1", True),
        ("SELECT 'SAVEPOINT'", False),
        ("ROLLBACK", False),
        ("SET LOCAL statement_timeout = 0", False),
        ("SELECT * FROM pg_catalog.pg_class", False),
    ],
)
def test_the_savepoint_filter_matches_only_savepoint_statements(statement: str, expected: bool) -> None:
    assert is_savepoint_statement(statement) is expected
