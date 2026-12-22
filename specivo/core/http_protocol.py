"""uvicorn's HTTP protocol, with an unfinished answer's connection dropped at once instead of drained.

When an app returns, or fails, after it started an answer but before its
last byte, uvicorn closes the connection with ``transport.close()``. That
close is graceful: the socket stays open until the client has read
everything already queued (uvicorn's write buffer, then the kernel's). For
the answers that end this way on purpose (a recording response cut by its
send pace, ``api.file_responses``) the client is a slow reader by
definition, so the queue may take hours to drain while the connection, and
the bundled nginx's connection slot in front of it, stay held.

:class:`AbortingHttpToolsProtocol` aborts the transport instead (a reset:
queued bytes are thrown away) whenever the app returns or raises with its
answer started and not finished, with ``SO_LINGER`` zero so the kernel
drops what it still had queued too. Such a connection cannot carry another
request anyway. A proxy in front (the bundled nginx, which relays these
answers unbuffered) still passes on what it had already received before it
sees the reset, then closes the client's connection.

An answer the app cut on purpose (:func:`mark_cut`, set by
``api.file_responses`` when a send pace ends a body) is logged here at INFO
and the cycle is marked disconnected (as it is once the reset lands), so
uvicorn does not add its ERROR line "ASGI callable returned without
completing response": ending such an answer is a decision of the app (a
player that stopped reading), not a failure. Any other unfinished answer is
reset the same way but keeps uvicorn's ERROR line, and an app that raises is
still logged by uvicorn at ERROR.

It overrides a private method of uvicorn (``_start_asgi_task``) and sets an
attribute of its private request cycle (``disconnected``); uvicorn is pinned
below its next minor version in ``pyproject.toml``, and
``tests/unit/test_http_protocol.py`` runs a real server and fails if the
override stops taking effect or uvicorn logs the ERROR again.

Run uvicorn with ``--http specivo.core.http_protocol:AbortingHttpToolsProtocol``
(the image, the dev stack and the E2E server do).
"""

from __future__ import annotations

import contextlib
import logging
import socket
import struct
from typing import TYPE_CHECKING, Any

from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

if TYPE_CHECKING:
    from collections.abc import Mapping

    from uvicorn._types import ASGI3Application, ASGIReceiveCallable, ASGISendCallable, Scope
    from uvicorn.protocols.http.httptools_impl import RequestResponseCycle

logger = logging.getLogger(__name__)

#: The value of uvicorn's ``--http`` option that selects this protocol.
HTTP_PROTOCOL = "specivo.core.http_protocol:AbortingHttpToolsProtocol"


#: ``SO_LINGER`` on, with no time: closing the socket sends a reset and drops the kernel's send queue.
_RESET_ON_CLOSE = struct.pack("ii", 1, 0)


#: The key in ``scope["state"]`` that marks an answer the app cut on purpose.
_CUT_KEY = "specivo.answer_cut"


def mark_cut(scope: Mapping[str, Any]) -> None:
    """Note that the app ends this answer unfinished on purpose (logged at INFO, not as uvicorn's ERROR).

    ``scope["state"]`` is one dict per request that every copy of the scope
    shares, so the mark reaches the protocol whichever middleware copied the
    scope on the way. Without a state dict (a test client) it does nothing.
    """
    state = scope.get("state")
    if isinstance(state, dict):
        state[_CUT_KEY] = True


def was_cut(scope: Mapping[str, Any]) -> bool:
    """Whether the app marked this answer as cut on purpose (:func:`mark_cut`)."""
    state = scope.get("state")
    return isinstance(state, dict) and state.get(_CUT_KEY) is True


def abort_if_unfinished(cycle: RequestResponseCycle) -> None:
    """Reset the connection of *cycle* if its answer started and did not finish (and the client is still there).

    ``transport.abort()`` alone drops only uvicorn's own write buffer: the
    socket is then closed normally, and the kernel still sends what it had
    queued before its FIN. With ``SO_LINGER`` set to zero first, the close is a
    reset and that queue goes too.
    """
    if not cycle.response_started or cycle.response_complete or cycle.disconnected:
        return
    sock = cycle.transport.get_extra_info("socket")
    if sock is not None:
        # A socket already gone has nothing queued either.
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, _RESET_ON_CLOSE)
    cycle.transport.abort()
    if was_cut(cycle.scope):
        # The connection is gone now; uvicorn would otherwise log the deliberate cut at ERROR.
        cycle.disconnected = True
        logger.info("Reset the connection of an answer cut on purpose: %r", cycle.scope.get("path", ""))


class AbortingHttpToolsProtocol(HttpToolsProtocol):
    """uvicorn's httptools protocol; an answer left unfinished resets its connection (module docstring)."""

    def _start_asgi_task(self, cycle: RequestResponseCycle, app: ASGI3Application) -> None:
        async def app_then_abort(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
            try:
                await app(scope, receive, send)
            finally:
                abort_if_unfinished(cycle)

        super()._start_asgi_task(cycle, app_then_abort)
