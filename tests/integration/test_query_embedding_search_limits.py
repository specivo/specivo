"""What bounds a search that asks the embeddings worker: the MCP budget, and the connection it gives back.

The MCP search tools (search, who_knows on a topic) spend a per-user budget, like signed-in searches on the
page and the REST API, and a read request hands its database connection back
while it waits for the worker.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from specivo.core.config import get_settings
from specivo.core.exceptions import AppError
from specivo.core.statement_timeout import RequestClass, request_class
from specivo.mcp.tools import _search
from specivo.mcp.tools.who_knows import _who_knows
from specivo.services.query_embedding_relay import release_read_connection as _release_read_connection
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


async def test_the_mcp_search_tool_is_metered_per_user(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "search_rate_limit_per_minute", 2)
    user = UserFactory.build(status="active")
    other = UserFactory.build(status="active")
    db_session.add_all([user, other])
    await db_session.flush()

    for _ in range(2):
        await _search(db_session, user, "quarterly report", mode="keyword")
    with pytest.raises(AppError) as refused:
        await _search(db_session, user, "quarterly report", mode="keyword")
    assert refused.value.code == "rate_limit_exceeded"
    assert refused.value.status_code == 429
    # Another user's budget is untouched.
    await _search(db_session, other, "quarterly report", mode="keyword")


async def test_a_long_mcp_query_is_cut(db_session: AsyncSession) -> None:
    user = UserFactory.build(status="active")
    db_session.add(user)
    await db_session.flush()
    out = await _search(db_session, user, "a" * 5000, mode="keyword")
    assert "a" * 1001 not in out


def _session(*, nested: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        new=(),
        dirty=(),
        deleted=(),
        info={},
        in_transaction=lambda: True,
        in_nested_transaction=lambda: nested,
        commit=AsyncMock(return_value=None),
    )


@pytest.mark.parametrize(
    ("cls", "nested", "released"),
    [
        (RequestClass.READ, False, True),
        (RequestClass.READ, True, False),
        (RequestClass.WRITE, False, False),
        (RequestClass.REPORT, False, False),
        (None, False, False),
    ],
    ids=["read", "read in a savepoint", "write", "report", "no request"],
)
async def test_only_a_read_gives_its_connection_back(cls: RequestClass | None, nested: bool, released: bool) -> None:
    session = _session(nested=nested)
    with request_class(cls):
        await _release_read_connection(session)  # type: ignore[arg-type]
    assert session.commit.await_count == (1 if released else 0)


@pytest.fixture
async def own_session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session that really commits: the rollback fixture's savepoint would make every release a no-op."""
    async with async_sessionmaker(db_engine, expire_on_commit=False)() as session:
        yield session
        await session.rollback()


async def test_a_clean_read_gives_its_connection_back(own_session: AsyncSession) -> None:
    await own_session.execute(text("SELECT 1"))
    with request_class(RequestClass.READ):
        assert await _release_read_connection(own_session) is True
    assert not own_session.in_transaction()


async def test_a_read_that_flushed_a_write_keeps_its_connection(own_session: AsyncSession) -> None:
    own_session.add(UserFactory.build(status="active"))
    await own_session.flush()
    with request_class(RequestClass.READ):
        assert await _release_read_connection(own_session) is False
    assert own_session.in_transaction()
    await own_session.rollback()  # nothing is kept
    await own_session.execute(text("SELECT 1"))  # a new transaction starts clean
    with request_class(RequestClass.READ):
        assert await _release_read_connection(own_session) is True


async def test_who_knows_on_a_topic_spends_the_mcp_search_budget(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "search_rate_limit_per_minute", 1)
    user = UserFactory.build(status="active")
    db_session.add(user)
    await db_session.flush()

    await _search(db_session, user, "quarterly report", mode="keyword")
    with pytest.raises(AppError) as refused:
        await _who_knows(db_session, user, "ANY", query="quarterly report")
    assert refused.value.code == "rate_limit_exceeded"
