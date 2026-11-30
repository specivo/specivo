"""The DEBUG SQL profiler over a real engine: a request past the cap keeps 200 records and counts every query."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.types import Receive, Scope, Send

from specivo.core import middleware
from specivo.core.middleware import SQLDebugMiddleware, install_sql_debug_hooks

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

QUERIES = middleware.SQL_DEBUG_MAX_QUERIES + 50


async def test_a_request_past_the_cap_reports_every_query_and_keeps_the_first() -> None:
    from specivo.testing.conftest_base import TEST_DB_URL

    # An engine of its own: the hooks stay on it, not on the engine the other tests share.
    engine = create_async_engine(TEST_DB_URL)
    install_sql_debug_hooks(engine)
    kept: list[object] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        async with engine.connect() as conn:
            for n in range(QUERIES):
                await conn.execute(text(f"SELECT {n}"))
        kept.append(scope["state"]["sql_debug_queries"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    try:
        async with AsyncClient(transport=ASGITransport(app=SQLDebugMiddleware(app)), base_url="http://test") as client:
            response = await client.get("/")
    finally:
        await engine.dispose()

    assert int(response.headers["x-sql-query-count"]) >= QUERIES
    log = kept[0]
    assert len(log) == middleware.SQL_DEBUG_MAX_QUERIES  # type: ignore[arg-type]
    assert sum(q.duration_ms for q in log) > 0  # type: ignore[attr-defined]
