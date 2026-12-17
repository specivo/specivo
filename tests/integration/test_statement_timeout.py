"""The statement timeout of each request class, end to end on PostgreSQL.

- every transaction a request's session begins gets its class's limit, a
  second one after a commit too, and nothing is set outside a request;
- ``run_bounded`` keeps the lower of its limit and the request's, and the
  request's limit is back after it;
- a statement past the limit is a 503 ``statement_timeout``: JSON for REST,
  a page for a browser, a short note for htmx;
- an MCP tool call gets a read or a write limit by its ``readOnlyHint`` and a
  tool error that says how to narrow the call.

The client fixtures replace ``get_db`` with a session on the test's
connection, so the HTTP tests below run a small app on the real ``get_db``
(and the real session factory, pointed at the test engine).
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi import FastAPI, Request, Response
from httpx import ASGITransport, AsyncClient
from mcp import Client
from sqlalchemy import delete, event, text
from sqlalchemy.exc import DBAPIError

from specivo.core.database import DbSession, RequestSession, get_engine, get_session_factory
from specivo.core.db_settings import get_database_settings
from specivo.core.exceptions import AppError, app_error_handler, database_error_handler
from specivo.core.security import anonymous_read_scope
from specivo.core.statement_timeout import RequestClass, StatementTimeoutMiddleware, current_class, request_class
from specivo.services.search_keyword import run_bounded
from tests.integration.test_mcp_transport import mcp_key  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("tool_engine")]

_SHOW = text("SHOW statement_timeout")


def _mini_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(StatementTimeoutMiddleware)
    app.add_exception_handler(DBAPIError, database_error_handler)
    app.add_exception_handler(AppError, app_error_handler)  # type: ignore[arg-type]

    async def probe(db: DbSession) -> dict[str, Any]:
        first = await db.scalar(_SHOW)
        await db.commit()
        # A second transaction of the same request gets the limit again.
        second = await db.scalar(_SHOW)
        return {"first": first, "second": second}

    for path in ("/api/v1/probe/", "/api/v1/ai-usage/report/", "/health/"):
        app.add_api_route(path, probe, methods=["GET", "POST"])

    async def slow(db: DbSession) -> None:
        await db.execute(text("SELECT pg_sleep(2)"))

    app.add_api_route("/api/v1/slow/", slow, methods=["GET"])
    app.add_api_route("/projects/slow/", slow, methods=["GET"])

    @app.get("/api/v1/bounded/")
    async def bounded(db: DbSession) -> dict[str, Any]:
        rows = await run_bounded(db, "SELECT current_setting('statement_timeout')", {})
        return {"inside": rows[0][0], "after": await db.scalar(_SHOW)}

    @app.get("/api/v1/bounded-slow/")
    async def bounded_slow(db: DbSession) -> dict[str, Any]:
        await run_bounded(db, "SELECT pg_sleep(2)", {})
        return {}

    @app.get("/api/v1/anonymous/")
    async def anonymous(
        request: Request, response: Response, db: DbSession, sleep: float = 0, direct: bool = False
    ) -> dict[str, Any]:
        async with anonymous_read_scope(request, response, db):
            in_scope = await db.scalar(_SHOW)
            if direct:  # a page's own query, outside a search
                await db.execute(text("SELECT pg_sleep(:sleep)"), {"sleep": sleep})
            sql = "SELECT current_setting('statement_timeout') FROM pg_sleep(:sleep)"
            rows = await run_bounded(db, sql, {"sleep": sleep})
        return {"scope": in_scope, "search": rows[0][0], "after": await db.scalar(_SHOW)}

    return app


@pytest.fixture
async def mini() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=_mini_app()), base_url="http://test") as client:
        yield client


@pytest.fixture
def short_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reads limited to 0.2 s, so a pg_sleep(2) is cut off quickly."""
    monkeypatch.setattr(get_database_settings(), "db_statement_timeout_read_seconds", 0.2)


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/api/v1/probe/", "10s"),
        ("POST", "/api/v1/probe/", "30s"),
        ("GET", "/api/v1/ai-usage/report/", "2min"),
        ("GET", "/health/", "3s"),
    ],
)
async def test_each_class_gets_its_limit_in_every_transaction(
    mini: AsyncClient, method: str, path: str, expected: str
) -> None:
    resp = await mini.request(method, path)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"first": expected, "second": expected}


async def test_zero_sets_nothing(mini: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """A limit of 0 leaves the server's own setting (of the role or database) in force."""
    async with get_session_factory()() as session:
        server_default = await session.scalar(_SHOW)
    monkeypatch.setattr(get_database_settings(), "db_statement_timeout_report_seconds", 0)
    seen: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *_args: Any) -> None:
        seen.append(statement)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        resp = await mini.get("/api/v1/ai-usage/report/")
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert resp.json() == {"first": server_default, "second": server_default}
    assert not [statement for statement in seen if "statement_timeout =" in statement]


async def test_a_savepoint_does_not_set_the_limit_again() -> None:
    """``after_begin`` fires for ``begin_nested`` as well; the listener leaves the savepoint alone."""
    fired: list[bool] = []

    def record(_session: Any, transaction: Any, _connection: Any) -> None:
        fired.append(bool(transaction.nested))

    event.listen(RequestSession, "after_begin", record)
    try:
        with request_class(RequestClass.READ):
            async with get_session_factory()() as session:
                await session.execute(text("SET LOCAL statement_timeout = 1500"))
                savepoint = await session.begin_nested()
                inside = await session.scalar(_SHOW)
                await savepoint.rollback()
    finally:
        event.remove(RequestSession, "after_begin", record)
    assert fired == [False, True]  # the outer transaction, then the savepoint
    assert inside == "1500ms"


async def test_an_anonymous_search_keeps_the_anonymous_limit(mini: AsyncClient) -> None:
    resp = await mini.get("/api/v1/anonymous/")
    assert resp.status_code == 200, resp.text
    # The search's savepoint keeps the stricter anonymous limit; the request's read limit comes back after.
    assert resp.json() == {"scope": "2s", "search": "2s", "after": "10s"}


async def test_an_anonymous_search_stops_at_the_anonymous_limit(mini: AsyncClient) -> None:
    started = time.monotonic()
    resp = await mini.get("/api/v1/anonymous/", params={"sleep": 5})
    elapsed = time.monotonic() - started
    assert resp.status_code == 503
    assert resp.json()["errors"][0]["code"] == "search_timeout"
    assert 1.5 < elapsed < 4, elapsed


async def test_an_anonymous_timeout_reports_the_anonymous_limit(mini: AsyncClient) -> None:
    resp = await mini.get("/api/v1/anonymous/", params={"sleep": 5, "direct": True})
    assert resp.status_code == 503
    error = resp.json()["errors"][0]
    assert error["code"] == "statement_timeout"
    assert "longer than 2 seconds" in error["message"]
    assert error["details"] == {"timeout_seconds": 2}


async def test_nothing_is_set_outside_a_request() -> None:
    """Tasks, commands and migrations keep the server's own setting."""
    async with get_session_factory()() as session:
        server_default = await session.scalar(_SHOW)
    with request_class(RequestClass.READ):
        async with get_session_factory()() as session:
            assert await session.scalar(_SHOW) == "10s"
    async with get_session_factory()() as session:
        assert await session.scalar(_SHOW) == server_default


async def test_run_bounded_keeps_the_lower_limit_and_restores_the_request_one(
    mini: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The search's own limit (15 s) is above the read limit: the request's wins.
    resp = await mini.get("/api/v1/bounded/")
    assert resp.json() == {"inside": "10s", "after": "10s"}
    # A search limit below the request's: the search's inside, the request's after.
    monkeypatch.setattr("specivo.services.search_keyword.SEARCH_STATEMENT_TIMEOUT_MS", 500)
    resp = await mini.get("/api/v1/bounded/")
    assert resp.json() == {"inside": "500ms", "after": "10s"}


@pytest.mark.usefixtures("short_read")
async def test_a_search_past_the_request_limit_is_still_a_search_timeout(mini: AsyncClient) -> None:
    resp = await mini.get("/api/v1/bounded-slow/")
    assert resp.status_code == 503
    assert resp.json()["errors"][0]["code"] == "search_timeout"


@pytest.mark.usefixtures("short_read")
async def test_rest_answers_503_statement_timeout(mini: AsyncClient, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING", logger="specivo.core.exceptions"):
        resp = await mini.get("/api/v1/slow/")
    assert resp.status_code == 503
    error = resp.json()["errors"][0]
    assert error["code"] == "statement_timeout"
    assert "longer than 0.2 seconds" in error["message"]
    assert error["details"] == {"timeout_seconds": 0.2}
    assert resp.headers["x-specivo-error"] == "statement_timeout"
    assert any("/api/v1/slow/" in r.getMessage() and "read" in r.getMessage() for r in caplog.records)


@pytest.mark.usefixtures("short_read")
async def test_a_browser_gets_a_page_and_htmx_a_note(mini: AsyncClient) -> None:
    page = await mini.get("/projects/slow/", headers={"Accept": "text/html"})
    assert page.status_code == 503
    assert page.headers["content-type"].startswith("text/html")
    assert "took longer than 0.2 seconds" in page.text

    note = await mini.get("/projects/slow/", headers={"HX-Request": "true"})
    assert note.status_code == 503
    assert note.headers["x-specivo-error"] == "statement_timeout"
    assert 'class="sp-request-timeout-inline"' in note.text


async def test_other_database_errors_are_not_swallowed(mini: AsyncClient) -> None:
    app = _mini_app()

    @app.get("/api/v1/broken/")
    async def broken(db: DbSession) -> None:
        await db.execute(text("SELECT * FROM no_such_table"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with pytest.raises(DBAPIError):
            await client.get("/api/v1/broken/")


async def test_the_real_app_answers_a_timeout_on_a_rest_read(
    auth_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route is classified, and the error mapped, by the application itself (``create_app``)."""
    from specivo.services.project_service import ProjectService

    seen: list[RequestClass | None] = []

    async def too_slow(self: Any, db: Any, *_args: Any, **_kwargs: Any) -> Any:
        seen.append(current_class())
        await db.execute(text("SET LOCAL statement_timeout = 50"))
        await db.execute(text("SELECT pg_sleep(1)"))

    monkeypatch.setattr(ProjectService, "list_projects", too_slow)
    resp = await auth_client.get("/api/v1/projects/")
    assert resp.status_code == 503, resp.text
    assert resp.json()["errors"][0]["code"] == "statement_timeout"
    assert seen == [RequestClass.READ]


# ---------------------------------------------------------------------------
# MCP
# ---------------------------------------------------------------------------


@pytest.fixture
def mcp_client_auth(mcp_key, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """The in-memory MCP client has no HTTP layer to stash the key: authenticate each call with it."""
    from specivo.mcp import app as mcp_app
    from specivo.mcp.auth import mcp_raw_key_var

    raw_key = mcp_key[0]
    real_authenticate = mcp_app.authenticate_mcp_tool

    async def authenticate(session: Any) -> Any:
        token = mcp_raw_key_var.set(raw_key)
        try:
            return await real_authenticate(session)
        finally:
            mcp_raw_key_var.reset(token)

    monkeypatch.setattr(mcp_app, "authenticate_mcp_tool", authenticate)


async def _cleanup_mcp(db_engine: Any, key_id: int) -> None:
    from specivo.models.agent_session import AgentSession
    from specivo.models.security_audit import SecurityAuditLog

    async with db_engine.begin() as conn:
        await conn.execute(delete(AgentSession).where(AgentSession.api_key_id == key_id))
        await conn.execute(
            delete(SecurityAuditLog).where(SecurityAuditLog.details["tool"].astext.in_(["whoami", "add_comment"]))
        )


@pytest.mark.serial
@pytest.mark.usefixtures("mcp_client_auth")
async def test_mcp_tools_get_a_read_or_write_limit(mcp_key, db_engine, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    from specivo.mcp.register import comments, lookups
    from specivo.mcp.server import mcp

    async def show(session: Any, *_args: Any) -> str:
        return str(await session.scalar(_SHOW))

    monkeypatch.setattr(lookups, "_whoami", show)
    monkeypatch.setattr(comments, "_add_comment", show)
    try:
        async with Client(mcp) as client:
            read = await client.call_tool("specivo_whoami", {})
            write = await client.call_tool("specivo_add_comment", {"issue_ref": "NOPE-1", "notes": "x"})
        assert read.content[0].text == "10s"  # type: ignore[union-attr]
        assert write.content[0].text == "30s"  # type: ignore[union-attr]
    finally:
        await _cleanup_mcp(db_engine, mcp_key[2])


@pytest.mark.serial
@pytest.mark.usefixtures("mcp_client_auth", "short_read")
async def test_mcp_timeout_is_a_tool_error_saying_how_to_narrow(
    mcp_key,  # noqa: F811
    db_engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from specivo.mcp.register import lookups
    from specivo.mcp.server import mcp

    async def slow(session: Any, *_args: Any) -> str:
        await session.execute(text("SELECT pg_sleep(2)"))
        return "never"

    monkeypatch.setattr(lookups, "_whoami", slow)
    try:
        async with Client(mcp) as client:
            result = await client.call_tool("specivo_whoami", {})
        assert result.is_error is True
        message = result.content[0].text  # type: ignore[union-attr]
        assert "took longer than 0.2 seconds" in message
        assert "statement_timeout" in message
        assert "Narrow the call" in message
    finally:
        await _cleanup_mcp(db_engine, mcp_key[2])
