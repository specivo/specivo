"""Refuse request paths that carry control characters, before anything matches the path.

No route of the app takes a control character in its path, but matchers can
disagree about them: Starlette's route regexes end in ``$`` and are used with
``match``, so ``.../media/%0A`` (a decoded trailing newline) reaches the route,
while a check that uses ``fullmatch`` does not see that path as the route's.
Refusing such paths first (400 ``invalid_path``) keeps every later matcher
(CSRF, ``Connection: close`` on refused uploads, the router) on the same paths.
The answer closes the connection: its body, if any, is never read.
"""

from __future__ import annotations

import json
import re

from starlette.types import ASGIApp, Receive, Scope, Send

# C0 controls and DEL, after percent-decoding (the ASGI path is decoded).
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

_BODY = json.dumps(
    {"errors": [{"code": "invalid_path", "message": "The request path contains control characters."}]}
).encode()


def has_control_characters(path: str) -> bool:
    """True when *path* (decoded) contains a C0 control character or DEL."""
    return _CONTROL.search(path) is not None


class ControlCharacterPathMiddleware:
    """Answer 400 ``invalid_path`` with ``Connection: close`` to HTTP requests whose path has control characters.

    A WebSocket handshake with such a path is closed before it is accepted (HTTP 403 to the client).
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or not has_control_characters(scope["path"]):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await send(
            {
                "type": "http.response.start",
                "status": 400,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(_BODY)).encode()),
                    (b"cache-control", b"no-store"),
                    (b"connection", b"close"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": _BODY})
