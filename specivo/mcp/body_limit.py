"""A cap on the size of an MCP request body, and a deadline for reading it.

The SDK reads a whole JSON-RPC body into memory and decodes it before any
tool runs, so a tool's own size check (``specivo_import_transcript`` refuses
content over 1 MiB) comes after the server has held the body and its Python
objects, many times its size. :class:`BodyLimit` wraps both MCP transports
(``specivo.mcp.mount``), outside their key check:

- a ``Content-Length`` over :data:`MCP_MAX_BODY_BYTES` is answered 413
  before anything else, and nothing of the body is read;
- otherwise nothing is read here either: the app behind gets a ``receive``
  that counts what it reads. The key check answers 401 without reading the
  body, so a request without a valid key never has its body read. When the
  body the app reads passes the cap (a chunked body, or one that sent more
  than it declared), or is not complete within :data:`MCP_BODY_READ_SECONDS`
  (a client that trickles bytes to hold the connection), the app is told
  the client went away, and the client gets 413 or 408 instead of whatever
  the app answered.

A refusal is a JSON-RPC error with no id, as for a body that cannot be
parsed. The Streamable HTTP transport logs the "client went away" it was
given as a failed POST, with a traceback; that record is dropped
(:class:`_RefusedBodyLogFilter`) for a request this guard refused, so a client
with a valid key cannot fill the log with tracebacks by sending oversize or
slow bodies. Requests without a body (the SSE stream's GET, a session's DELETE)
pass through as they are, and once the body is complete the app's later
``receive`` calls (waiting for a disconnect) have no deadline.
"""

from __future__ import annotations

import contextvars
import json
import logging
import time
from typing import Any

import anyio
from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: The largest MCP request body accepted, in bytes. The largest tool call is a transcript import of
#: 1 MiB of text, which JSON can double (escaped quotes and line breaks, or non-ASCII text sent as
#: ``\\uXXXX``); the rest is headroom for the envelope. The bundled nginx has the same limit on ``/mcp/``.
MCP_MAX_BODY_BYTES = 4 * 1024 * 1024
#: How long a request body may take to arrive, from the app's first read: 4 MiB at about 0.5 Mbit/s.
MCP_BODY_READ_SECONDS = 60.0

#: JSON-RPC "Invalid Request".
_INVALID_REQUEST = -32600
_TOO_LARGE = 413
_TOO_SLOW = 408


#: The guard of the request being handled, for the log filter below.
_current_guard: contextvars.ContextVar[_Guard | None] = contextvars.ContextVar("mcp_body_guard", default=None)
#: The SDK logger and message of a POST whose body could not be read (``mcp.server.streamable_http``).
_SDK_POST_LOGGER = "mcp.server.streamable_http"
_SDK_POST_FAILED = "Error handling POST request"


class _RefusedBodyLogFilter(logging.Filter):
    """Drop the SDK's "Error handling POST request" record when this guard refused the body: the refusal answered."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.msg != _SDK_POST_FAILED:
            return True
        guard = _current_guard.get()
        return guard is None or guard.refusal is None


logging.getLogger(_SDK_POST_LOGGER).addFilter(_RefusedBodyLogFilter())


class BodyLimit:
    """ASGI middleware: 413 for a body over *limit* bytes, 408 for one not read within *deadline* seconds."""

    def __init__(
        self, app: ASGIApp, *, limit: int = MCP_MAX_BODY_BYTES, deadline: float = MCP_BODY_READ_SECONDS
    ) -> None:
        self.app = app
        self.limit = limit
        self.deadline = deadline

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            await self.app(scope, receive, send)
            return
        declared = _content_length(scope)
        if declared is not None and declared > self.limit:
            await _refuse(send, _TOO_LARGE, f"Request body is larger than {self.limit // (1024 * 1024)} MiB")
            return
        guard = _Guard(receive, send, self.limit, self.deadline)
        token = _current_guard.set(guard)
        try:
            await self.app(scope, guard.receive, guard.send)
        except Exception:
            # An app that raises on the "client went away" we gave it (the SSE message post does):
            # the refusal is the answer, not an error to log.
            if guard.refusal is None:
                raise
        finally:
            _current_guard.reset(token)
            await guard.finish()


class _Guard:
    """The ``receive`` and ``send`` one request's app gets: counted, timed, and replaced on a refusal."""

    def __init__(self, receive: Receive, send: Send, limit: int, deadline: float) -> None:
        self._receive = receive
        self._send = send
        self._limit = limit
        self._deadline = deadline
        self._read = 0
        self._started: float | None = None
        self._complete = False
        #: The refusal (status, message) once the body broke a rule; the app's own answer is then dropped.
        self.refusal: tuple[int, str] | None = None
        self._answered = False

    async def receive(self) -> Message:
        if self.refusal is not None:
            return {"type": "http.disconnect"}
        if self._complete:
            return await self._receive()
        if self._started is None:
            self._started = time.monotonic()
        left = self._deadline - (time.monotonic() - self._started)
        message: Message | None = None
        if left > 0:
            with anyio.move_on_after(left):
                message = await self._receive()
        if message is None:
            self.refusal = (_TOO_SLOW, "Request body was not received in time")
            return {"type": "http.disconnect"}
        if message["type"] == "http.request":
            self._read += len(message.get("body", b""))
            if self._read > self._limit:
                self.refusal = (_TOO_LARGE, f"Request body is larger than {self._limit // (1024 * 1024)} MiB")
                return {"type": "http.disconnect"}
            self._complete = not message.get("more_body", False)
        return message

    async def send(self, message: Message) -> None:
        if self.refusal is None:
            if message["type"] == "http.response.start":
                self._answered = True
            await self._send(message)
            return
        if not self._answered:  # the app's answer to a body it never got: ours instead
            self._answered = True
            await _refuse(self._send, *self.refusal)

    async def finish(self) -> None:
        """After the app: the refusal, when the app gave up reading without answering."""
        if self.refusal is not None and not self._answered:
            self._answered = True
            await _refuse(self._send, *self.refusal)


async def _refuse(send: Send, status: int, message: str) -> None:
    payload = json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": _INVALID_REQUEST, "message": message}})
    body = payload.encode()
    start: dict[str, Any] = {
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"connection", b"close"),
        ],
    }
    await send(start)
    await send({"type": "http.response.body", "body": body})


def _content_length(scope: Scope) -> int | None:
    """The declared ``Content-Length``; None when absent or not a number."""
    for name, value in scope.get("headers", []):
        if name.lower() == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None
