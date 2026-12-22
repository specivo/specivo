"""``Connection: close`` on every answer to a large upload but a success.

A refused upload is usually refused before its body has arrived: the caller,
the free space, the quota or the caller's upload slots are checked first, and
the size, the pace and the deadline while it arrives. If the response left the
connection open, the server would read (and throw away) the rest of the body
before the next request could use the connection: up to the route's ceiling,
at whatever pace the client chooses. ``Connection: close`` makes uvicorn close
the connection once the response is sent instead, and tells the client and any
proxy in front that the connection ends there.

The middleware adds it to any response outside 2xx to a request that matches
(method and path), whatever made it: a route's error, an exception handler, a
dependency (401), a middleware inside this one (CSRF 403, TrustedHost 400) or
the router's redirect of the path without its trailing slash (307, sent before
the body is read). Successful responses keep the connection: they come only
once the whole body has been read. Unhandled errors
(500) are answered by Starlette's ``ServerErrorMiddleware`` outside every
middleware, and uvicorn closes the connection after those anyway.
"""

from __future__ import annotations

import re

from starlette.types import ASGIApp, Message, Receive, Scope, Send

_CONNECTION = b"connection"
_CLOSE = b"close"


class CloseOnRefusalMiddleware:
    """Add ``Connection: close`` to every non-2xx answer to ``method`` requests whose path matches ``path``."""

    def __init__(self, app: ASGIApp, *, method: str, path: re.Pattern[str]) -> None:
        self.app = app
        self.method = method.upper()
        self.path = path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != self.method or not self.path.fullmatch(scope["path"]):
            await self.app(scope, receive, send)
            return

        async def send_closing_on_refusal(message: Message) -> None:
            if message["type"] == "http.response.start" and not 200 <= message["status"] < 300:
                headers = [(name, value) for name, value in message.get("headers", []) if name.lower() != _CONNECTION]
                headers.append((_CONNECTION, _CLOSE))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_closing_on_refusal)
