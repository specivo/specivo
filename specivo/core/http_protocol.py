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
answer started and not finished. Such a connection cannot carry another
request anyway. nginx sees its upstream reset and closes the client's
connection too. uvicorn still logs its own line for the unfinished answer.

Run uvicorn with ``--http specivo.core.http_protocol:AbortingHttpToolsProtocol``
(the image, the dev stack and the E2E server do).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

if TYPE_CHECKING:
    from uvicorn._types import ASGI3Application, ASGIReceiveCallable, ASGISendCallable, Scope
    from uvicorn.protocols.http.httptools_impl import RequestResponseCycle

#: The value of uvicorn's ``--http`` option that selects this protocol.
HTTP_PROTOCOL = "specivo.core.http_protocol:AbortingHttpToolsProtocol"


def abort_if_unfinished(cycle: RequestResponseCycle) -> None:
    """Reset the connection of *cycle* if its answer started and did not finish (and the client is still there)."""
    if cycle.response_started and not cycle.response_complete and not cycle.disconnected:
        cycle.transport.abort()


class AbortingHttpToolsProtocol(HttpToolsProtocol):
    """uvicorn's httptools protocol; an answer left unfinished resets its connection (module docstring)."""

    def _start_asgi_task(self, cycle: RequestResponseCycle, app: ASGI3Application) -> None:
        async def app_then_abort(scope: Scope, receive: ASGIReceiveCallable, send: ASGISendCallable) -> None:
            try:
                await app(scope, receive, send)
            finally:
                abort_if_unfinished(cycle)

        super()._start_asgi_task(cycle, app_then_abort)
