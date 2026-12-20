"""MCP event streams and the API key: a stream opens only for a key usable now, and closes once it is not.

The transport's key check passes a key it found usable from an address
again from it for 30 s without a DB check. A message POST is checked again
by its tool call; an event stream has no tool call, so it is checked afresh
when it opens and again while it is open (``specivo.mcp.stream_key_watch``).
Both the legacy SSE stream and a Streamable HTTP session's GET stream.

A tool call on the legacy SSE transport refused when it runs (the key
deactivated within the transport's cache) is audited with the address and
request id of the POST that carried it, not with none.

The real app with real keys; every test uses addresses of its own.
"""

from __future__ import annotations

import json
from typing import Any

import anyio
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.mcp import stream_key_watch
from specivo.models.auth import ApiKey
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration.mcp_asgi_harness import INIT_PARAMS, OpenStream
from tests.integration.mcp_real_app import SseStream, committed_keys, from_address, mcp_app

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_ACCEPT = "application/json, text/event-stream"
_WHOAMI = {"name": "specivo_whoami", "arguments": {}}


@pytest.fixture
def quick_recheck(monkeypatch: pytest.MonkeyPatch) -> None:
    """Open streams check their key every 0.2 s instead of every minute."""
    monkeypatch.setattr(stream_key_watch, "RECHECK_SECONDS", 0.2)


async def _deactivate(engine: AsyncEngine, key_id: int) -> None:
    async with engine.begin() as conn:
        await conn.execute(update(ApiKey).where(ApiKey.id == key_id).values(is_active=False))


async def _refusals(engine: AsyncEngine, ip: str) -> list[SecurityAuditLog]:
    stmt = only_own_audit_rows(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == AuditEvent.AUTH_FAILURE.value)
        .where(SecurityAuditLog.ip_address == ip)
        .order_by(SecurityAuditLog.id)
    )
    async with AsyncSession(engine, expire_on_commit=False) as session:
        return list((await session.execute(stmt)).scalars())


async def _sse_handshake(sse: SseStream, ip: str) -> None:
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT_PARAMS}
    assert "result" in await sse.call(init, ip=ip, request_id="streamkey-init")
    done = await sse.post({"jsonrpc": "2.0", "method": "notifications/initialized"}, ip=ip, request_id="streamkey-ok")
    assert done.status == 202


# ---------------------------------------------------------------------------
# Legacy SSE
# ---------------------------------------------------------------------------


async def test_sse_a_key_deactivated_within_the_transport_cache_opens_no_new_stream(db_engine: AsyncEngine) -> None:
    ip = "198.51.100.211"
    async with committed_keys(db_engine, "streamkey_sse_open", {}) as [(raw, key_id)], mcp_app(db_engine) as app:
        async with anyio.create_task_group() as tg:
            first = SseStream(app, tg, raw)
            await first.connect(ip)  # the key now passes the transport from this address for 30 s
            await _deactivate(db_engine, key_id)

            second = SseStream(app, tg, raw)
            await second.open(ip)
            with anyio.fail_after(5):
                await second.closed.wait()
            assert second.stream.capture.status == 401
            tg.cancel_scope.cancel()


async def test_sse_an_open_stream_closes_once_its_key_is_deactivated(db_engine: AsyncEngine, quick_recheck) -> None:
    ip = "198.51.100.212"
    async with committed_keys(db_engine, "streamkey_sse_watch", {}) as [(raw, key_id)], mcp_app(db_engine) as app:
        async with anyio.create_task_group() as tg:
            sse = SseStream(app, tg, raw)
            await sse.connect(ip)
            await anyio.sleep(0.5)
            assert not sse.closed.is_set(), "a usable key keeps its stream"
            await _deactivate(db_engine, key_id)
            with anyio.fail_after(5):
                await sse.closed.wait()
            tg.cancel_scope.cancel()


async def test_sse_an_ended_stream_returns_while_its_key_is_still_usable(db_engine: AsyncEngine) -> None:
    """The key watch (every minute) does not keep the GET alive once the client has gone."""
    ip = "198.51.100.216"
    async with committed_keys(db_engine, "streamkey_sse_end", {}) as [(raw, _key_id)], mcp_app(db_engine) as app:
        async with anyio.create_task_group() as tg:
            sse = SseStream(app, tg, raw)
            await sse.connect(ip)
            sse.stream.hang_up()
            with anyio.fail_after(5):
                await sse.closed.wait()


async def test_sse_a_tool_call_refused_when_it_runs_is_audited_with_its_posts_address_and_request(
    db_engine: AsyncEngine,
) -> None:
    opening, calling = "198.51.100.213", "198.51.100.217"
    async with committed_keys(db_engine, "streamkey_sse_row", {}) as [(raw, key_id)], mcp_app(db_engine) as app:
        async with anyio.create_task_group() as tg:
            sse = SseStream(app, tg, raw)
            await sse.connect(opening)
            await _sse_handshake(sse, opening)
            call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": _WHOAMI}
            # A call from the second address puts the key in the transport's cache for that address too.
            assert (await sse.call(call, ip=calling, request_id="streamkey-call-ok"))["result"]["isError"] is False

            await _deactivate(db_engine, key_id)
            # The transport passes the key from its cache; the tool call itself refuses it.
            reply = await sse.call({**call, "id": 3}, ip=calling, request_id="streamkey-call-refused")
            assert reply["result"]["isError"] is True
            tg.cancel_scope.cancel()

    from specivo.mcp import audit_hold

    await audit_hold.drain()
    assert await _refusals(db_engine, opening) == []
    [row] = await _refusals(db_engine, calling)
    assert row.details == {"reason": "api_key_inactive", "source": "mcp", "api_key_id": key_id}
    assert (row.ip_address, row.request_id) == (calling, "streamkey-call-refused")


# ---------------------------------------------------------------------------
# Streamable HTTP: a session's GET stream
# ---------------------------------------------------------------------------


async def _open_session(app, ip: str, raw: str) -> str:  # type: ignore[no-untyped-def]
    async with from_address(app, ip) as http:
        headers = {"Authorization": f"Bearer {raw}", "Accept": _ACCEPT}
        init = await http.post(
            "/mcp/", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT_PARAMS}
        )
        assert init.status_code == 200, init.text
        session_id = init.headers["mcp-session-id"]
        done = await http.post(
            "/mcp/",
            headers={**headers, "Mcp-Session-Id": session_id, "Mcp-Protocol-Version": "2025-06-18"},
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert done.status_code in (200, 202), done.text
        return session_id


def _get_scope(ip: str, raw: str, session_id: str) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "server": ("testserver", 80),
        "client": (ip, 50000),
        "path": "/mcp/",
        "raw_path": b"/mcp/",
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"host", b"testserver"),
            (b"authorization", f"Bearer {raw}".encode()),
            (b"accept", b"text/event-stream"),
            (b"mcp-session-id", session_id.encode()),
            (b"mcp-protocol-version", b"2025-06-18"),
        ],
    }


async def _get_stream(app, tg, ip: str, raw: str, session_id: str) -> tuple[OpenStream, anyio.Event]:  # type: ignore[no-untyped-def]
    stream, closed = OpenStream(), anyio.Event()

    async def serve() -> None:
        try:
            await app(_get_scope(ip, raw, session_id), stream.receive, stream.capture)
        finally:
            closed.set()

    tg.start_soon(serve)
    with anyio.fail_after(5):
        await stream.capture.started.wait()
    return stream, closed


async def test_streamable_a_key_deactivated_within_the_transport_cache_opens_no_get_stream(
    db_engine: AsyncEngine,
) -> None:
    ip = "198.51.100.214"
    async with committed_keys(db_engine, "streamkey_get_open", {}) as [(raw, key_id)], mcp_app(db_engine) as app:
        session_id = await _open_session(app, ip, raw)  # the key now passes the transport from this address
        await _deactivate(db_engine, key_id)
        async with anyio.create_task_group() as tg:
            stream, closed = await _get_stream(app, tg, ip, raw, session_id)
            with anyio.fail_after(5):
                await closed.wait()
            assert stream.capture.status == 401
            assert json.loads(stream.capture.raw_body)["error"]["message"] == "Invalid or expired API key"


async def test_streamable_an_open_get_stream_closes_once_its_key_is_deactivated(
    db_engine: AsyncEngine, quick_recheck
) -> None:
    ip = "198.51.100.215"
    async with committed_keys(db_engine, "streamkey_get_watch", {}) as [(raw, key_id)], mcp_app(db_engine) as app:
        session_id = await _open_session(app, ip, raw)
        async with anyio.create_task_group() as tg:
            stream, closed = await _get_stream(app, tg, ip, raw, session_id)
            assert stream.capture.status == 200
            await anyio.sleep(0.5)
            assert not closed.is_set(), "a usable key keeps its stream"
            await _deactivate(db_engine, key_id)
            with anyio.fail_after(5):
                await closed.wait()
            tg.cancel_scope.cancel()
