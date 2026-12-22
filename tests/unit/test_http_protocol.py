"""uvicorn with ``AbortingHttpToolsProtocol``: an unfinished answer resets its connection at once.

A real uvicorn server on a loopback socket and a client that does not read:
the app starts a large answer, gives up mid-body (as a recording response cut
by its send pace does) and returns. With uvicorn's own protocol the
connection would stay open until the client had read every queued byte;
with this one it is reset, and the queued bytes never arrive.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
import pytest
import uvicorn
import uvloop

from specivo.core.http_protocol import HTTP_PROTOCOL, AbortingHttpToolsProtocol

pytestmark = pytest.mark.unit

#: One body message: uvicorn queues it whole, then makes the next send wait for the reader.
CHUNK = 32 * 1024 * 1024
#: The client's receive buffer.
CLIENT_BUFFER = 64 * 1024
#: The declared length: more than is ever sent.
DECLARED = 4 * CHUNK


async def _cut_short(scope: dict, receive: object, send: object) -> None:
    """Start a large answer, queue what the transport takes for half a second, then return unfinished."""
    if scope["type"] == "lifespan":
        return
    await send(  # type: ignore[operator]
        {"type": "http.response.start", "status": 200, "headers": [(b"content-length", str(DECLARED).encode())]}
    )
    with anyio.move_on_after(0.5):
        for _ in range(DECLARED // CHUNK - 1):
            await send({"type": "http.response.body", "body": b"x" * CHUNK, "more_body": True})  # type: ignore[operator]


@asynccontextmanager
async def _serving(protocol: type | str) -> AsyncIterator[int]:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    config = uvicorn.Config(_cut_short, http=protocol, lifespan="off", log_level="critical")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[listener]))
    for _ in range(500):
        if server.started:
            break
        await asyncio.sleep(0.01)
    try:
        yield port
    finally:
        server.should_exit = True
        server.force_exit = True
        await asyncio.wait_for(task, timeout=10)
        listener.close()


async def _bytes_after_stalling(port: int) -> int:
    """Ask, read nothing for a second (the app gives up meanwhile), then read until the connection ends."""
    # A small receive buffer, as a reader that has stopped would leave: the rest waits on the server's side.
    client = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, CLIENT_BUFFER)
    client.connect(("127.0.0.1", port))
    client.setblocking(False)
    reader, writer = await asyncio.open_connection(sock=client)
    writer.write(b"GET / HTTP/1.1\r\nhost: test\r\n\r\n")
    await writer.drain()
    await asyncio.sleep(1.5)
    received = 0
    try:
        while True:
            chunk = await asyncio.wait_for(reader.read(1024 * 1024), timeout=5)
            if not chunk:
                break
            received += len(chunk)
    except ConnectionResetError:
        pass
    finally:
        writer.close()
    return received


LOOPS = {"asyncio": asyncio.new_event_loop, "uvloop": uvloop.new_event_loop}


async def _received(protocol: type | str) -> int:
    async with _serving(protocol) as port:
        return await _bytes_after_stalling(port)


@pytest.mark.parametrize("loop", sorted(LOOPS))
def test_an_unfinished_answer_resets_its_connection(loop: str) -> None:
    """Run on both loops: the image's uvicorn picks uvloop."""
    with asyncio.Runner(loop_factory=LOOPS[loop]) as runner:
        received = runner.run(_received(AbortingHttpToolsProtocol))
    # The app queued a whole chunk before it gave up; the reset throws it away, the kernel's send
    # queue included (only what had already reached the client's side may still be read).
    assert received < 2 * 1024 * 1024


@pytest.mark.parametrize("loop", sorted(LOOPS))
def test_uvicorns_own_protocol_would_drain_it_all(loop: str) -> None:
    """The control: a graceful close delivers everything queued, at the reader's pace."""
    with asyncio.Runner(loop_factory=LOOPS[loop]) as runner:
        received = runner.run(_received("httptools"))
    assert received >= CHUNK


def test_the_option_names_the_class() -> None:
    module, name = HTTP_PROTOCOL.split(":")
    assert module == AbortingHttpToolsProtocol.__module__
    assert name == AbortingHttpToolsProtocol.__name__
