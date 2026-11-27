"""A small in-process WebSocket driver for tests, and a realtime runtime on the test transaction.

``httpx.ASGITransport`` speaks HTTP only, and Starlette's ``TestClient`` runs
the application in another thread and event loop, which breaks the engine
and the rollback fixtures. This module calls the ASGI application directly
with a ``websocket`` scope, on the test's own event loop:

.. code-block:: python

    async with realtime_runtime(app) as runtime:          # hub on app.state, loopback publisher
        async with ws_connect(app, "/ws/") as ws:
            await ws.send_json({"v": 1, "type": "auth", "payload": {"ticket": ticket}})
            ready = await ws.receive_json()
            ...
            code = await ws.wait_closed()

:func:`realtime_runtime` starts the runtime of :mod:`specivo.realtime.router`
without a Redis broker. Its database sessions come from the ``get_db``
override the client fixtures install, so the hub sees the test's own
uncommitted rows; they are opened one at a time, since they share the test's
connection. Events published with ``publish`` (after the session commits) and
``publish_now`` go straight into the hub through a :class:`LoopbackPublisher`,
round-tripped through JSON as Redis would.

A handshake the application refuses before accepting raises
:class:`WebSocketRejected` (an ASGI server answers it with HTTP 403). Once the
server closes the socket, receiving raises :class:`WebSocketClosed` with the
close code.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

DEFAULT_HOST = "test"
DEFAULT_ORIGIN = "http://test"
DEFAULT_TIMEOUT = 3.0


class WebSocketRejected(Exception):  # noqa: N818 - reads as a condition
    """The application closed the socket before accepting it (HTTP 403 from a server)."""

    def __init__(self, status: int = 403) -> None:
        super().__init__(f"handshake refused with HTTP {status}")
        self.status = status


class WebSocketClosed(Exception):  # noqa: N818
    """The server closed the socket."""

    def __init__(self, code: int, reason: str = "") -> None:
        super().__init__(f"closed with {code} {reason}".strip())
        self.code = code
        self.reason = reason


class TestWebSocket:
    """The client end of one in-process WebSocket."""

    __test__ = False  # not a pytest test class

    def __init__(self, app: Any, scope: dict[str, Any]) -> None:
        self.app = app
        self.scope = scope
        self._to_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._from_app: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self.close_code: int | None = None
        self.close_reason: str = ""

    # -- ASGI side ---------------------------------------------------------

    async def _receive(self) -> dict[str, Any]:
        return await self._to_app.get()

    async def _send(self, message: dict[str, Any]) -> None:
        if message["type"] == "websocket.close":
            # The client acknowledges the close, as a browser would.
            self._to_app.put_nowait({"type": "websocket.disconnect", "code": message.get("code", 1000)})
        await self._from_app.put(message)

    async def _run(self) -> None:
        try:
            await self.app(self.scope, self._receive, self._send)
        finally:
            # An application that returns without closing: the server closes with 1000.
            await self._from_app.put({"type": "_app.done"})

    # -- client side -------------------------------------------------------

    async def connect(self, wait: float = DEFAULT_TIMEOUT) -> None:
        self._task = asyncio.create_task(self._run(), name="test-websocket-app")
        await self._to_app.put({"type": "websocket.connect"})
        message = await self._next(wait)
        if message["type"] == "websocket.accept":
            return
        if message["type"] == "websocket.http.response.start":
            raise WebSocketRejected(int(message.get("status", 403)))
        raise WebSocketRejected(403)

    async def _next(self, wait: float) -> dict[str, Any]:
        async with asyncio.timeout(wait):
            message = await self._from_app.get()
        if message["type"] == "_app.done" and self._task is not None and self._task.done():
            exc = self._task.exception()
            if exc is not None:
                raise exc
        return message

    async def send_text(self, text: str) -> None:
        await self._to_app.put({"type": "websocket.receive", "text": text})

    async def send_bytes(self, data: bytes) -> None:
        await self._to_app.put({"type": "websocket.receive", "bytes": data})

    async def send_json(self, data: Any) -> None:
        await self.send_text(json.dumps(data))

    async def receive_json(self, wait: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
        """The next message from the server; raises :class:`WebSocketClosed` once it closed the socket."""
        if self.close_code is not None:
            raise WebSocketClosed(self.close_code, self.close_reason)
        message = await self._next(wait)
        if message["type"] in ("websocket.close", "_app.done"):
            self.close_code = int(message.get("code", 1000))
            self.close_reason = str(message.get("reason") or "")
            raise WebSocketClosed(self.close_code, self.close_reason)
        if message["type"] != "websocket.send":
            raise AssertionError(f"unexpected ASGI message {message!r}")
        text = message.get("text")
        if text is None:
            text = message["bytes"].decode()
        data: dict[str, Any] = json.loads(text)
        return data

    async def receive_type(
        self, msg_type: str, wait: float = DEFAULT_TIMEOUT, *, skip: Iterable[str] = ("ping",)
    ) -> dict[str, Any]:
        """The next message of *msg_type*, skipping the types in *skip*; anything else fails."""
        skipped = set(skip)
        async with asyncio.timeout(wait):
            while True:
                data = await self.receive_json(wait)
                if data.get("type") == msg_type:
                    return data
                if data.get("type") not in skipped:
                    raise AssertionError(f"expected {msg_type!r}, got {data!r}")

    async def wait_closed(self, wait: float = DEFAULT_TIMEOUT) -> int:
        """Read until the server closes the socket; returns the close code."""
        async with asyncio.timeout(wait):
            while True:
                try:
                    await self.receive_json(wait)
                except WebSocketClosed as exc:
                    return exc.code

    async def expect_nothing(self, seconds: float = 0.2, *, skip: Iterable[str] = ("ping",)) -> None:
        """Fail if a message other than those in *skip* arrives within *seconds*."""
        skipped = set(skip)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                while True:
                    data = await self.receive_json(seconds + 1)
                    if data.get("type") not in skipped:
                        raise AssertionError(f"expected no message, got {data!r}")

    async def close(self, code: int = 1000) -> None:
        """Disconnect from the client side and wait for the application to finish."""
        if self._task is None:
            return
        if not self._task.done():
            await self._to_app.put({"type": "websocket.disconnect", "code": code})
            try:
                async with asyncio.timeout(DEFAULT_TIMEOUT):
                    await asyncio.shield(self._task)
            except TimeoutError:
                self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._task


def websocket_scope(
    path: str,
    *,
    headers: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
    host: str | None = DEFAULT_HOST,
    origin: str | None = DEFAULT_ORIGIN,
    client: tuple[str, int] = ("127.0.0.1", 50000),
    query_string: str = "",
) -> dict[str, Any]:
    """An ASGI ``websocket`` scope; ``host`` and ``origin`` set the headers of the same name (None leaves one out)."""
    pairs: list[tuple[str, str]] = []
    if host is not None:
        pairs.append(("host", host))
    if origin is not None:
        pairs.append(("origin", origin))
    if headers:
        pairs.extend(headers.items() if isinstance(headers, Mapping) else headers)
    return {
        "type": "websocket",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "scheme": "ws",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": query_string.encode(),
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in pairs],
        "client": client,
        "server": (host or DEFAULT_HOST, 80),
        "subprotocols": [],
        "state": {},
    }


@asynccontextmanager
async def ws_connect(app: Any, path: str = "/ws/", **scope_kwargs: Any) -> AsyncIterator[TestWebSocket]:
    """Open a WebSocket to *app*; see :func:`websocket_scope` for the arguments."""
    ws = TestWebSocket(app, websocket_scope(path, **scope_kwargs))
    try:
        await ws.connect()
        yield ws
    finally:
        await ws.close()


# ---------------------------------------------------------------------------
# Runtime on the test transaction
# ---------------------------------------------------------------------------


class LoopbackPublisher:
    """Hands published events straight to a hub's ``dispatch``, round-tripped through JSON."""

    def __init__(self, dispatch: Callable[[dict[str, Any]], None]) -> None:
        self._dispatch = dispatch
        self.published: list[Any] = []

    def _deliver(self, event: Any) -> None:
        self.published.append(event)
        self._dispatch(json.loads(json.dumps(event.to_channel_message())))

    def dispatch(self, events: Sequence[Any]) -> None:
        for event in events:
            self._deliver(event)

    async def send_now(self, event: Any) -> None:
        self._deliver(event)

    async def drain(self) -> None:
        return None

    def types(self) -> list[str]:
        return [e.type for e in self.published]


def serialized_override_sessions(app: Any) -> Callable[[], AbstractAsyncContextManager[AsyncSession]]:
    """Short sessions from the app's ``get_db`` override, one at a time (they share one connection)."""
    from specivo.core.database import get_db

    override = app.dependency_overrides.get(get_db)
    if override is None:
        raise RuntimeError("realtime_runtime needs the get_db override of a client fixture")
    lock = asyncio.Lock()
    factory = asynccontextmanager(override)

    @asynccontextmanager
    async def open_session() -> AsyncIterator[AsyncSession]:
        async with lock, factory() as session:
            yield session

    return open_session


@asynccontextmanager
async def realtime_runtime(app: Any, *, with_broker: bool = False, **overrides: Any) -> AsyncIterator[Any]:
    """Start a realtime runtime on ``app.state.realtime`` for the block; *overrides* set its limits.

    By default there is no Redis broker: a :class:`LoopbackPublisher`
    (``runtime.loopback``) delivers published events to the hub. With
    *with_broker* the real broker subscribes to the test Redis and a
    ``RedisPublisher`` publishes there (serial tests only: the channel is
    shared; the suite's default publisher records instead). The
    previous publisher and ``app.state.realtime`` are restored afterwards.
    """
    from specivo.realtime.publisher import RedisPublisher, get_publisher, set_publisher
    from specivo.realtime.router import create_runtime

    runtime = create_runtime(open_session=serialized_override_sessions(app), with_broker=with_broker, **overrides)
    previous_publisher = get_publisher()
    if not with_broker:
        loopback = LoopbackPublisher(runtime.hub.dispatch)
        runtime.loopback = loopback  # type: ignore[attr-defined]
        set_publisher(loopback)
    else:
        set_publisher(RedisPublisher())
    previous_state = getattr(app.state, "realtime", None)
    await runtime.start()
    if runtime.broker is not None:
        async with asyncio.timeout(DEFAULT_TIMEOUT):
            await runtime.broker.connected.wait()
    app.state.realtime = runtime
    try:
        yield runtime
    finally:
        app.state.realtime = previous_state
        await runtime.stop()
        set_publisher(previous_publisher)
