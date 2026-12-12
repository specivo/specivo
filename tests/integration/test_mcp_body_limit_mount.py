"""Both MCP transports of the real app refuse a body over the cap before auth or the SDK reads it.

``specivo.mcp.body_limit`` wraps the Streamable HTTP and the SSE mounts. An
oversized body gets 413 even with no key at all, so nothing behind the cap
(the key check, the SDK's JSON parsing, a tool) ever runs for it; a body
within the cap reaches the auth check as before (401 without a key).
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from httpx import AsyncClient

from specivo.mcp import auth as mcp_auth
from specivo.mcp.body_limit import MCP_MAX_BODY_BYTES

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_PATHS = ("/mcp/", "/mcp/sse/messages/?session_id=00000000000000000000000000000000")


@pytest.fixture
def key_checks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every key the transport's auth check is asked about."""
    seen: list[str] = []
    real = mcp_auth.SpvTokenVerifier.verify_token

    async def verify(self: mcp_auth.SpvTokenVerifier, token: str):  # type: ignore[no-untyped-def]
        seen.append(token)
        return await real(self, token)

    monkeypatch.setattr(mcp_auth.SpvTokenVerifier, "verify_token", verify)
    return seen


@pytest.mark.parametrize("path", _PATHS)
async def test_a_declared_oversized_body_is_refused_before_the_key_is_checked(
    client: AsyncClient, key_checks: list[str], path: str
) -> None:
    resp = await client.post(
        path,
        content=b"{" + b" " * MCP_MAX_BODY_BYTES + b"}",
        headers={"Authorization": "Bearer spv_not_checked", "Content-Type": "application/json"},
    )
    assert resp.status_code == 413, resp.text
    assert resp.json()["error"]["code"] == -32600
    assert key_checks == []


@pytest.mark.parametrize("path", _PATHS)
async def test_a_streamed_oversized_body_is_refused_too(client: AsyncClient, key_checks: list[str], path: str) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(5):
            yield b" " * (1024 * 1024)

    resp = await client.post(
        path,
        content=chunks(),
        headers={"Authorization": "Bearer spv_not_checked", "Content-Type": "application/json"},
    )
    assert resp.status_code == 413, resp.text
    assert key_checks == []


@pytest.mark.parametrize("path", _PATHS)
async def test_a_body_within_the_cap_reaches_the_auth_check(client: AsyncClient, path: str) -> None:
    resp = await client.post(
        path,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "padding": "x" * (MCP_MAX_BODY_BYTES // 2)},
    )
    assert resp.status_code == 401
