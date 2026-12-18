"""What bounds a search that asks the embeddings worker: the MCP budget, and the connection it gives back.

The MCP search tool spends a per-user budget, like signed-in searches on the
page and the REST API, and a read request hands its database connection back
while it waits for the worker.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.exceptions import AppError
from specivo.core.statement_timeout import RequestClass, request_class
from specivo.mcp.tools import _search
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
        in_transaction=lambda: True, in_nested_transaction=lambda: nested, commit=AsyncMock(return_value=None)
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


async def test_rows_stay_usable_after_the_release(db_session: AsyncSession) -> None:
    user = UserFactory.build(status="active")
    db_session.add(user)
    await db_session.flush()
    with request_class(RequestClass.READ):
        await _release_read_connection(db_session)
    assert user.login  # expire_on_commit is off: no lazy load after the commit
