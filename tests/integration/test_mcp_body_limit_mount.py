"""Both MCP transports of the real app: an oversized body is refused, and no body is read before the key check.

``specivo.mcp.body_limit`` wraps the Streamable HTTP and the SSE mounts. A
declared length over the cap gets 413 before the key is even checked; a body
without one is left to the key check, which answers 401 without reading a
byte of it; a body within the cap reaches the key check as before. (The
refusal of an authenticated chunked body past the cap, and of a slow one, is
in ``tests/unit/test_mcp_body_limit.py``.)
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


def _chunks(counter: list[int]) -> AsyncIterator[bytes]:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(8):
            counter[0] += 1
            yield b" " * (1024 * 1024)

    return chunks()


@pytest.mark.parametrize("path", _PATHS)
@pytest.mark.parametrize("key", ["spv_not_a_key", "spv_" + "x" * 40], ids=["malformed", "unknown"])
async def test_a_streamed_body_without_a_usable_key_is_answered_401_unread(
    client: AsyncClient, key_checks: list[str], path: str, key: str
) -> None:
    """No Content-Length: the key check (its form, then the DB) answers first, and not one chunk is pulled."""
    pulled = [0]
    resp = await client.post(
        path,
        content=_chunks(pulled),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    assert resp.status_code == 401, resp.text
    assert key_checks == [key] and pulled == [0]


async def test_an_sse_stream_is_not_opened_for_an_unknown_key(client: AsyncClient) -> None:
    resp = await client.get("/mcp/sse/", headers={"Authorization": "Bearer spv_" + "x" * 40})
    assert resp.status_code == 401, resp.text


@pytest.mark.parametrize("path", _PATHS)
async def test_a_body_within_the_cap_reaches_the_auth_check(client: AsyncClient, path: str) -> None:
    resp = await client.post(
        path,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "padding": "x" * (MCP_MAX_BODY_BYTES // 2)},
    )
    assert resp.status_code == 401
