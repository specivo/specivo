"""A cap on the size of an MCP request body, applied before the MCP SDK reads it.

The SDK reads a whole JSON-RPC body into memory and decodes it before any
tool runs, so a tool's own size check (``specivo_import_transcript`` refuses
content over 1 MiB) comes after the server has held the body and its Python
objects, many times its size. :class:`BodyLimit` wraps both MCP transports
(``specivo.mcp.mount``) and answers 413 for a body over
:data:`MCP_MAX_BODY_BYTES`:

- a ``Content-Length`` over the limit is refused before a byte is read;
- a body sent without one (chunked) is read only up to the limit, and
  refused as soon as it passes it.

A body within the limit is read here and handed on unchanged (a client
that goes away before its body is complete gets no answer). The refusal is
a JSON-RPC error with no id, as for a body that cannot be parsed. Requests
without a body (the SSE stream's GET, a session's DELETE) pass through as
they are.
"""

from __future__ import annotations

import json
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: The largest MCP request body accepted, in bytes. The largest tool call is a transcript import of
#: 1 MiB of text, which JSON can double (escaped quotes and line breaks, or non-ASCII text sent as
#: ``\\uXXXX``); the rest is headroom for the envelope. The bundled nginx has the same limit on ``/mcp/``.
MCP_MAX_BODY_BYTES = 4 * 1024 * 1024

#: JSON-RPC "Invalid Request".
_INVALID_REQUEST = -32600


class BodyLimit:
    """ASGI middleware that refuses an HTTP request whose body is over *limit* bytes with 413."""

    def __init__(self, app: ASGIApp, *, limit: int = MCP_MAX_BODY_BYTES) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        declared = _content_length(scope)
        if declared is not None and declared > self.limit:
            await self._refuse(send)
            return
        try:
            body = await _read_up_to(receive, self.limit)
        except _ClientGoneError:
            return
        if body is None:
            await self._refuse(send)
            return
        await self.app(scope, _replay(body, receive), send)

    async def _refuse(self, send: Send) -> None:
        payload = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": _INVALID_REQUEST,
                    "message": f"Request body is larger than {self.limit // (1024 * 1024)} MiB",
                },
            }
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode()),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": payload})


class _ClientGoneError(Exception):
    """The client disconnected before its body was complete."""


def _content_length(scope: Scope) -> int | None:
    """The declared ``Content-Length``; None when absent or not a number."""
    for name, value in scope.get("headers", []):
        if name.lower() == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


async def _read_up_to(receive: Receive, limit: int) -> bytes | None:
    """The whole body, or None as soon as it passes *limit* bytes (the rest is never read)."""
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] != "http.request":  # the client went away: nothing to answer
            raise _ClientGoneError
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
        if not message.get("more_body", False):
            return b"".join(chunks)


def _replay(body: bytes, receive: Receive) -> Receive:
    """A ``receive`` that gives *body* once, then what the client sends next (its disconnect)."""
    sent = False

    async def replay() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            message: dict[str, Any] = {"type": "http.request", "body": body, "more_body": False}
            return message
        return await receive()

    return replay
