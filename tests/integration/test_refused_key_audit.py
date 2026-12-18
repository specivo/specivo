"""Refused API keys in the audit log: which key, and where the refused call came from.

- **Which key.** A refusal of a key that exists (inactive, expired, used from
  an address its allowlist forbids) names it in ``details["api_key_id"]`` and
  in its throttle key, so two keys refused from one address are counted
  apart. An unknown key never gets an id.
- **Where from.** An MCP key refused when a tool runs is recorded with the
  address, request id and user agent of the HTTP request that carried the
  call, on both transports (Streamable HTTP and legacy SSE), not those of the
  request that opened the session. The same address is the one checked
  against the key's IP allowlist.
- **Without Valkey** every refusal is written, with its key id.

Every audit read is scoped to the rows this test inserted; every test uses addresses of its own.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

import anyio
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.redis import get_redis
from specivo.core.utils import utcnow
from specivo.models.auth import ApiKey
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import audit_throttle
from specivo.services.api_key_service import ApiKeyService
from specivo.services.audit_throttle import ADDRESSES_SUFFIX, COUNT_SUFFIX, KEY_PREFIX, ROW_SUFFIX, SPAN_SUFFIX
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.conftest_base import global_engine_on, only_own_audit_rows
from tests.integration.mcp_asgi_harness import INIT_PARAMS, Capture, OpenStream, wait_for

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


async def _rows(db: AsyncSession | AsyncEngine, ip_prefix: str) -> list[SecurityAuditLog]:
    """This test's ``auth_failure`` rows from addresses starting with *ip_prefix*, oldest first."""
    stmt = only_own_audit_rows(
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == AuditEvent.AUTH_FAILURE.value)
        .where(SecurityAuditLog.ip_address.startswith(ip_prefix))
        .order_by(SecurityAuditLog.id)
        .execution_options(populate_existing=True)
    )
    if isinstance(db, AsyncSession):
        return list((await db.execute(stmt)).scalars())
    async with AsyncSession(db, expire_on_commit=False) as session:
        return list((await session.execute(stmt)).scalars())


def _user(login: str) -> User:
    login = f"{login}_{uuid.uuid4().hex[:8]}"
    return User(login=login, email=f"{login}@example.com", display_name=login, status="active", is_service_account=True)


async def _make_keys(session: AsyncSession, login: str, *specs: dict[str, Any]) -> list[tuple[str, int]]:
    """Keys of one new service account, made from *specs* (``create_key`` arguments); ``(raw, id)`` each."""
    user = _user(login)
    session.add(user)
    await session.flush()
    made = []
    for n, spec in enumerate(specs):
        record, raw = await ApiKeyService().create_key(session, user.id, name=f"{login}-{n}", **spec)
        made.append((raw, record.id))
    await session.flush()
    return made


@asynccontextmanager
async def _committed_keys(
    engine: AsyncEngine, login: str, *specs: dict[str, Any]
) -> AsyncIterator[list[tuple[str, int]]]:
    """:func:`_make_keys`, committed (for MCP, which checks keys on connections of its own); removed afterwards."""
    async with engine.begin() as conn:
        made = await _make_keys(AsyncSession(bind=conn, expire_on_commit=False), login, *specs)
    try:
        yield made
    finally:
        key_ids = [key_id for _raw, key_id in made]
        async with engine.begin() as conn:
            user_ids = select(ApiKey.user_id).where(ApiKey.id.in_(key_ids)).scalar_subquery()
            await conn.execute(delete(User).where(User.id.in_(user_ids)))
            await conn.execute(delete(ApiKey).where(ApiKey.id.in_(key_ids)))


def _from(app: FastAPI, ip: str) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app, client=(ip, 50000)), base_url="http://test")


def _bearer(raw: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw}"}


async def _counted(key: str) -> str | None:
    """The count of left-out events waiting under the throttle *key*."""
    value = await (await get_redis()).get(f"{KEY_PREFIX}{key}{COUNT_SUFFIX}")
    return None if value is None else str(value)


_ALLOWLIST = {"ip_allowlist": ["203.0.113.0/24"]}


def _error(code: str, message: str) -> dict[str, Any]:
    """One entry of an error response's ``errors``: no key id anywhere."""
    return {"code": code, "message": message, "field": None, "details": None}


# ---------------------------------------------------------------------------
# REST: which key
# ---------------------------------------------------------------------------


async def test_a_key_used_from_a_forbidden_address_is_named(client: AsyncClient, db_session: AsyncSession) -> None:
    ip = "198.51.100.161"
    app = client._transport.app  # type: ignore[attr-defined]
    [(raw, key_id)] = await _make_keys(db_session, "refkey_ipf", _ALLOWLIST)
    async with _from(app, ip) as http:
        for _ in range(3):
            response = await http.get("/api/v1/my/api-keys/", headers=_bearer(raw))
            assert response.status_code == 403
    assert response.json()["errors"] == [_error("api_key_ip_forbidden", "Client IP not allowed by key allowlist")]
    async with _from(app, "203.0.113.9") as allowed:
        assert (await allowed.get("/api/v1/my/api-keys/", headers=_bearer(raw))).status_code == 200

    [row] = await _rows(db_session, ip)
    assert row.details == {"reason": "api_key_ip_forbidden", "api_key_id": key_id}
    assert row.ip_address == ip and row.request_id is not None
    assert await _counted(f"auth_failure:{ip}:api_key_ip_forbidden:{key_id}") == "2"


@pytest.mark.parametrize("reason", ["api_key_inactive", "api_key_expired"])
async def test_an_inactive_or_expired_key_is_named(client: AsyncClient, db_session: AsyncSession, reason: str) -> None:
    ip = "198.51.100.162" if reason == "api_key_inactive" else "198.51.100.163"
    app = client._transport.app  # type: ignore[attr-defined]
    [(raw, key_id)] = await _make_keys(db_session, "refkey_dead", {})
    change = {"is_active": False} if reason == "api_key_inactive" else {"expires_at": utcnow() - timedelta(days=1)}
    await db_session.execute(update(ApiKey).where(ApiKey.id == key_id).values(**change))
    async with _from(app, ip) as http:
        response = await http.get("/api/v1/my/api-keys/", headers=_bearer(raw))
    assert response.status_code == 401
    message = "API key is inactive" if reason == "api_key_inactive" else "API key has expired"
    assert response.json()["errors"] == [_error(reason, message)]

    [row] = await _rows(db_session, ip)
    assert row.details == {"reason": reason, "api_key_id": key_id}


async def test_a_deactivated_accounts_key_is_answered_like_an_unknown_one_and_named_in_the_log(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    ip = "198.51.100.167"
    app = client._transport.app  # type: ignore[attr-defined]
    [(raw, key_id)] = await _make_keys(db_session, "refkey_gone", {})
    await db_session.execute(
        update(User)
        .where(User.id == select(ApiKey.user_id).where(ApiKey.id == key_id).scalar_subquery())
        .values(status="deactivated")
    )
    async with _from(app, ip) as http:
        refused = await http.get("/api/v1/my/api-keys/", headers=_bearer(raw))
        unknown = await http.get("/api/v1/my/api-keys/", headers=_bearer("spv_" + "x" * 40))
    # The caller cannot tell the two apart.
    assert (refused.status_code, refused.json()) == (unknown.status_code, unknown.json())

    rows = await _rows(db_session, ip)
    assert sorted((r.details for r in rows), key=len) == [
        {"reason": "api_key_invalid"},
        {"reason": "api_key_invalid", "api_key_id": key_id},
    ]


async def test_an_unknown_key_gets_no_key_id(client: AsyncClient, db_session: AsyncSession) -> None:
    ip = "198.51.100.164"
    app = client._transport.app  # type: ignore[attr-defined]
    async with _from(app, ip) as http:
        for raw in ("spv_" + "z" * 40, "spv_" + "y" * 40):
            assert (await http.get("/api/v1/my/api-keys/", headers=_bearer(raw))).status_code == 401

    [row] = await _rows(db_session, ip)
    assert row.details == {"reason": "api_key_invalid"}
    # One throttle key for every unknown key from the address: a sender cannot add keys by choosing new ones.
    redis = await get_redis()
    names = {key.removeprefix(KEY_PREFIX) async for key in redis.scan_iter(match=f"{KEY_PREFIX}auth_failure:{ip}:*")}
    key = f"auth_failure:{ip}:api_key_invalid"
    assert key in names
    assert names <= {key + suffix for suffix in ("", COUNT_SUFFIX, ADDRESSES_SUFFIX, ROW_SUFFIX, SPAN_SUFFIX)}
    assert await _counted(f"auth_failure:{ip}:api_key_invalid") == "1"


async def test_two_real_keys_from_one_address_are_throttled_apart(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    ip = "198.51.100.165"
    app = client._transport.app  # type: ignore[attr-defined]
    [(first, first_id), (second, second_id)] = await _make_keys(db_session, "refkey_two", _ALLOWLIST, _ALLOWLIST)
    async with _from(app, ip) as http:
        for _ in range(3):
            for raw in (first, second):
                assert (await http.get("/api/v1/my/api-keys/", headers=_bearer(raw))).status_code == 403

    rows = await _rows(db_session, ip)
    assert sorted(row.details["api_key_id"] for row in rows) == sorted([first_id, second_id])
    for key_id in (first_id, second_id):
        assert await _counted(f"auth_failure:{ip}:api_key_ip_forbidden:{key_id}") == "2"


async def test_without_valkey_every_refusal_of_a_real_key_is_written_with_its_id(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unavailable() -> Any:
        raise ConnectionError("Valkey is down")

    monkeypatch.setattr(audit_throttle, "get_redis", unavailable)
    ip = "198.51.100.166"
    app = client._transport.app  # type: ignore[attr-defined]
    [(raw, key_id)] = await _make_keys(db_session, "refkey_novalkey", _ALLOWLIST)
    async with _from(app, ip) as http:
        for _ in range(3):
            assert (await http.get("/api/v1/my/api-keys/", headers=_bearer(raw))).status_code == 403

    rows = await _rows(db_session, ip)
    assert [row.details for row in rows] == [{"reason": "api_key_ip_forbidden", "api_key_id": key_id}] * 3


# ---------------------------------------------------------------------------
# MCP: the refused call's own request, on both transports
# ---------------------------------------------------------------------------

_ACCEPT = "application/json, text/event-stream"
_WHOAMI = {"name": "specivo_whoami", "arguments": {}}


def _sse_json(text: str) -> dict[str, Any]:
    for line in text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    return json.loads(text)


@asynccontextmanager
async def _mcp_app(db_engine: AsyncEngine) -> AsyncIterator[FastAPI]:
    """The real app with its MCP session manager running, on this test's engine."""
    from specivo.main import create_app
    from specivo.mcp.mount import get_mcp_session_manager

    with global_engine_on(db_engine):
        app = create_app()
        manager = get_mcp_session_manager()
        assert manager is not None
        async with manager.run():
            yield app


async def _streamable_open(http: AsyncClient, raw: str) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {raw}", "Accept": _ACCEPT, "User-Agent": "opening-agent/1"}
    init = await http.post(
        "/mcp/",
        headers={**headers, "X-Request-ID": "refkey-opening-request"},
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT_PARAMS},
    )
    assert init.status_code == 200, init.text
    headers = {**headers, "Mcp-Session-Id": init.headers["mcp-session-id"], "Mcp-Protocol-Version": "2025-06-18"}
    await http.post("/mcp/", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    return headers


async def _streamable_post(http: AsyncClient, headers: dict[str, str], request_id: str) -> Any:
    return await http.post(
        "/mcp/",
        headers={**headers, "User-Agent": "calling-agent/2", "X-Request-ID": request_id},
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": _WHOAMI},
    )


async def _streamable_call(http: AsyncClient, headers: dict[str, str], request_id: str) -> dict[str, Any]:
    return _sse_json((await _streamable_post(http, headers, request_id)).text)["result"]


async def _streamable_refused(http: AsyncClient, headers: dict[str, str], request_id: str) -> bool:
    """The transport looks the key up from the call's own address first: refused there with 401."""
    return (await _streamable_post(http, headers, request_id)).status_code == 401


@pytest.mark.serial
async def test_streamable_http_a_key_deactivated_mid_session_is_refused_with_the_calls_request(
    db_engine: AsyncEngine,
) -> None:
    opening, calling = "198.51.100.171", "198.51.100.172"
    async with _committed_keys(db_engine, "refkey_shttp", {}) as [(raw, key_id)], _mcp_app(db_engine) as app:
        async with _from(app, opening) as first, _from(app, calling) as second:
            headers = await _streamable_open(first, raw)
            assert (await _streamable_call(first, headers, "refkey-allowed-call"))["isError"] is False
            async with db_engine.begin() as conn:
                await conn.execute(update(ApiKey).where(ApiKey.id == key_id).values(is_active=False))

            # The same session, from another address.
            assert await _streamable_refused(second, headers, "refkey-refused-call")

    [row] = await _rows(db_engine, "198.51.100.17")
    assert row.details == {"reason": "api_key_inactive", "source": "mcp", "api_key_id": key_id}
    assert (row.ip_address, row.request_id, row.user_agent) == (calling, "refkey-refused-call", "calling-agent/2")


@pytest.mark.serial
async def test_streamable_http_checks_a_keys_allowlist_against_the_calls_address(db_engine: AsyncEngine) -> None:
    allowed, forbidden = "203.0.113.181", "198.51.100.181"
    spec = {"ip_allowlist": ["203.0.113.0/24"]}
    async with _committed_keys(db_engine, "refkey_shttp_ipf", spec) as [(raw, key_id)], _mcp_app(db_engine) as app:
        async with _from(app, allowed) as inside, _from(app, forbidden) as outside:
            headers = await _streamable_open(inside, raw)
            assert (await _streamable_call(inside, headers, "refkey-inside"))["isError"] is False
            assert await _streamable_refused(outside, headers, "refkey-outside")

    [row] = await _rows(db_engine, forbidden)
    assert row.details == {"reason": "api_key_ip_forbidden", "source": "mcp", "api_key_id": key_id}
    assert row.request_id == "refkey-outside"


@pytest.mark.serial
async def test_streamable_http_a_session_opened_from_a_forbidden_address_is_refused_and_names_the_key(
    db_engine: AsyncEngine,
) -> None:
    forbidden = "198.51.100.182"
    async with _committed_keys(db_engine, "refkey_open_ipf", _ALLOWLIST) as [(raw, key_id)], _mcp_app(db_engine) as app:
        async with _from(app, forbidden) as outside:
            opened = await outside.post(
                "/mcp/",
                headers={"Authorization": f"Bearer {raw}", "Accept": _ACCEPT, "X-Request-ID": "refkey-open-refused"},
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT_PARAMS},
            )
            assert opened.status_code == 401
            assert str(key_id) not in opened.text

    [row] = await _rows(db_engine, forbidden)
    assert row.details == {"reason": "api_key_ip_forbidden", "source": "mcp", "api_key_id": key_id}
    assert row.request_id == "refkey-open-refused"


def _sse_scope(method: str, path: str, query: bytes, *, raw: str, ip: str, request_id: str) -> dict[str, Any]:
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


class _Sse:
    """One legacy SSE stream on the real app; each POST may come from its own address."""

    def __init__(self, app: FastAPI, tg: anyio.abc.TaskGroup, raw: str) -> None:
        self.app, self.tg, self.raw = app, tg, raw
        self.stream = OpenStream()
        self.endpoint = ""

    async def connect(self, ip: str) -> None:
        scope = _sse_scope("GET", "/mcp/sse/", b"", raw=self.raw, ip=ip, request_id="refkey-sse-stream")
        self.tg.start_soon(self.app, scope, self.stream.receive, self.stream.capture)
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
        scope = _sse_scope("POST", parts.path, parts.query.encode(), raw=self.raw, ip=ip, request_id=request_id)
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


@pytest.mark.serial
async def test_sse_a_key_deactivated_mid_session_is_refused_with_the_calls_request(db_engine: AsyncEngine) -> None:
    opening, calling = "198.51.100.191", "198.51.100.192"
    async with _committed_keys(db_engine, "refkey_sse", {}) as [(raw, key_id)], _mcp_app(db_engine) as app:
        async with anyio.create_task_group() as tg:
            sse = _Sse(app, tg, raw)
            await sse.connect(opening)
            init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT_PARAMS}
            assert "result" in await sse.call(init, ip=opening, request_id="refkey-sse-init")
            done = await sse.post(
                {"jsonrpc": "2.0", "method": "notifications/initialized"}, ip=opening, request_id="refkey-sse-done"
            )
            assert done.status == 202
            call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": _WHOAMI}
            assert (await sse.call(call, ip=opening, request_id="refkey-sse-ok"))["result"]["isError"] is False

            async with db_engine.begin() as conn:
                await conn.execute(update(ApiKey).where(ApiKey.id == key_id).values(is_active=False))
            refused = {**call, "id": 3}
            # The transport looks the key up from the call's own address first: refused there with 401.
            rejected = await sse.post(refused, ip=calling, request_id="refkey-sse-refused")
            assert rejected.status == 401, (rejected.status, rejected.raw_body)
            tg.cancel_scope.cancel()

    [row] = await _rows(db_engine, "198.51.100.19")
    assert row.details == {"reason": "api_key_inactive", "source": "mcp", "api_key_id": key_id}
    assert (row.ip_address, row.request_id, row.user_agent) == (
        calling,
        "refkey-sse-refused",
        "sse-agent/refkey-sse-refused",
    )
