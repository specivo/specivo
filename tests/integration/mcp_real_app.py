"""The real app's MCP transports with real API keys, driven at the ASGI level.

Keys are committed (MCP checks them on connections of its own) and removed
afterwards; each request may come from an address of its own, and a legacy
SSE stream can be held open while its message posts come and go.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import anyio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.models.auth import ApiKey
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.testing.conftest_base import global_engine_on
from tests.integration.mcp_asgi_harness import Capture, OpenStream, wait_for


def service_account(login: str) -> User:
    login = f"{login}_{uuid.uuid4().hex[:8]}"
    return User(login=login, email=f"{login}@example.com", display_name=login, status="active", is_service_account=True)


async def make_keys(session: AsyncSession, login: str, *specs: dict[str, Any]) -> list[tuple[str, int]]:
    """Keys of one new service account, made from *specs* (``create_key`` arguments); ``(raw, id)`` each."""
    user = service_account(login)
    session.add(user)
    await session.flush()
    made = []
    for n, spec in enumerate(specs):
        record, raw = await ApiKeyService().create_key(session, user.id, name=f"{login}-{n}", **spec)
        made.append((raw, record.id))
    await session.flush()
    return made


@asynccontextmanager
async def committed_keys(
    engine: AsyncEngine, login: str, *specs: dict[str, Any]
) -> AsyncIterator[list[tuple[str, int]]]:
    """:func:`make_keys`, committed (for MCP, which checks keys on connections of its own); removed afterwards."""
    async with engine.begin() as conn:
        made = await make_keys(AsyncSession(bind=conn, expire_on_commit=False), login, *specs)
    try:
        yield made
    finally:
        key_ids = [key_id for _raw, key_id in made]
        async with engine.begin() as conn:
            user_ids = select(ApiKey.user_id).where(ApiKey.id.in_(key_ids)).scalar_subquery()
            await conn.execute(delete(User).where(User.id.in_(user_ids)))
            await conn.execute(delete(ApiKey).where(ApiKey.id.in_(key_ids)))


def from_address(app: FastAPI, ip: str) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app, client=(ip, 50000)), base_url="http://test")


@asynccontextmanager
async def mcp_app(db_engine: AsyncEngine) -> AsyncIterator[FastAPI]:
    """The real app with its MCP session manager running, on this test's engine."""
    from specivo.main import create_app
    from specivo.mcp.mount import get_mcp_session_manager

    with global_engine_on(db_engine):
        app = create_app()
        manager = get_mcp_session_manager()
        assert manager is not None
        async with manager.run():
            yield app


def sse_scope(method: str, path: str, query: bytes, *, raw: str, ip: str, request_id: str) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "server": ("testserver", 80),
        "client": (ip, 50000),
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": query,
        "headers": [
            (b"host", b"testserver"),
            (b"authorization", f"Bearer {raw}".encode()),
            (b"content-type", b"application/json"),
            (b"accept", b"text/event-stream" if method == "GET" else b"application/json"),
            (b"user-agent", f"sse-agent/{request_id}".encode()),
            (b"x-request-id", request_id.encode()),
        ],
    }


class SseStream:
    """One legacy SSE stream on the real app; each POST may come from its own address."""

    def __init__(self, app: FastAPI, tg: anyio.abc.TaskGroup, raw: str) -> None:
        self.app, self.tg, self.raw = app, tg, raw
        self.stream = OpenStream()
        self.endpoint = ""
        #: Set when the server has finished the stream's GET (refused, or closed by the server).
        self.closed = anyio.Event()

    async def open(self, ip: str) -> None:
        """Start the stream's GET; it may be refused (see ``closed`` and ``stream.capture.status``)."""
        scope = sse_scope("GET", "/mcp/sse/", b"", raw=self.raw, ip=ip, request_id="refkey-sse-stream")

        async def serve() -> None:
            try:
                await self.app(scope, self.stream.receive, self.stream.capture)
            finally:
                self.closed.set()

        self.tg.start_soon(serve)
        await self.stream.capture.started.wait()

    async def connect(self, ip: str) -> None:
        await self.open(ip)
        await wait_for(lambda: any(name == "endpoint" for name, _ in self.stream.capture.events()))
        self.endpoint = next(data for name, data in self.stream.capture.events() if name == "endpoint")

    async def post(self, body: dict[str, Any], *, ip: str, request_id: str) -> Capture:
        parts = urlsplit(self.endpoint)
        raw_body = json.dumps(body).encode()
        delivered = False

        async def receive() -> dict[str, Any]:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            await anyio.sleep_forever()
            raise AssertionError("unreachable")

        cap = Capture()
        scope = sse_scope("POST", parts.path, parts.query.encode(), raw=self.raw, ip=ip, request_id=request_id)
        with anyio.fail_after(10):
            await self.app(scope, receive, cap)
        return cap

    async def call(self, body: dict[str, Any], *, ip: str, request_id: str) -> dict[str, Any]:
        accepted = await self.post(body, ip=ip, request_id=request_id)
        assert accepted.status == 202, (accepted.status, accepted.raw_body)
        await wait_for(lambda: self.stream.capture.reply(body["id"]) is not None)
        reply = self.stream.capture.reply(body["id"])
        assert reply is not None
        return reply
