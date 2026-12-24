"""``CloseOnRefusalMiddleware``: ``Connection: close`` on refusals of matching requests only, and its wiring."""

from __future__ import annotations

import re

import pytest
from starlette.types import Message, Receive, Scope, Send

from specivo.api.v1.meeting_media import upload_path
from specivo.core.close_on_refusal import CloseOnRefusalMiddleware

pytestmark = [pytest.mark.unit]

_PATH = upload_path("/api/v1")


def _answering(status: int, headers: list[tuple[bytes, bytes]] | None = None):
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": status, "headers": list(headers or [])})
        await send({"type": "http.response.body", "body": b""})

    return app


async def _headers(app, method: str, path: str) -> list[tuple[bytes, bytes]]:
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    await app({"type": "http", "method": method, "path": path, "headers": []}, receive, send)
    return list(sent[0].get("headers", []))


@pytest.mark.parametrize("status", [400, 401, 403, 404, 408, 413, 415, 422, 429, 503, 507])
async def test_a_refused_upload_closes(status: int) -> None:
    app = CloseOnRefusalMiddleware(_answering(status), method="POST", path=_PATH)
    headers = await _headers(app, "POST", "/api/v1/projects/ACME/meetings/12/media/")
    assert (b"connection", b"close") in headers


@pytest.mark.parametrize("status", [301, 307, 308])
async def test_a_redirect_of_an_upload_closes(status: int) -> None:
    """The router redirects the path without its slash before reading the body."""
    app = CloseOnRefusalMiddleware(_answering(status), method="POST", path=_PATH)
    headers = await _headers(app, "POST", "/api/v1/projects/ACME/meetings/12/media")
    assert (b"connection", b"close") in headers


@pytest.mark.parametrize("status", [200, 201, 204])
async def test_a_success_keeps_the_connection(status: int) -> None:
    app = CloseOnRefusalMiddleware(_answering(status), method="POST", path=_PATH)
    headers = await _headers(app, "POST", "/api/v1/projects/ACME/meetings/12/media/")
    assert all(name != b"connection" for name, _ in headers)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("DELETE", "/api/v1/projects/ACME/meetings/12/media/"),
        ("GET", "/api/v1/projects/ACME/meetings/12/media/stream/"),
        ("POST", "/api/v1/projects/ACME/meetings/12/transcript/"),
        ("POST", "/api/v1/attachments/"),
        ("POST", "/x/api/v1/projects/ACME/meetings/12/media/"),
        ("POST", "/api/v1/projects/ACME/meetings/12/media/\n"),
    ],
)
async def test_other_requests_are_left_alone(method: str, path: str) -> None:
    app = CloseOnRefusalMiddleware(_answering(413), method="POST", path=_PATH)
    assert all(name != b"connection" for name, _ in await _headers(app, method, path))


async def test_a_connection_header_of_the_app_is_replaced_not_doubled() -> None:
    app = CloseOnRefusalMiddleware(_answering(429, [(b"Connection", b"keep-alive")]), method="POST", path=_PATH)
    headers = await _headers(app, "POST", "/api/v1/projects/ACME/meetings/12/media")
    assert [h for h in headers if h[0].lower() == b"connection"] == [(b"connection", b"close")]


async def test_websockets_and_lifespan_pass_through() -> None:
    seen: list[str] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["type"])

    app = CloseOnRefusalMiddleware(inner, method="POST", path=_PATH)
    await app({"type": "lifespan"}, None, None)  # type: ignore[arg-type]
    await app({"type": "websocket", "path": "/ws/"}, None, None)  # type: ignore[arg-type]
    assert seen == ["lifespan", "websocket"]


def test_the_pattern_has_the_routes_shape_under_the_stealth_prefix() -> None:
    pattern = upload_path("/hidden/api/v1")
    assert pattern.fullmatch("/hidden/api/v1/projects/ACME/meetings/12/media/")
    assert pattern.fullmatch("/hidden/api/v1/projects/ACME/meetings/12/media")
    assert not pattern.fullmatch("/api/v1/projects/ACME/meetings/12/media/")
    assert not pattern.fullmatch("/hidden/api/v1/projects/ACME/meetings/+1/media/")
    assert not pattern.fullmatch("/hidden/api/v1/projects/ACME/meetings/12/media/stream/")


def test_the_app_wraps_the_upload_route_with_the_middleware() -> None:
    """Wired in ``create_app`` for POST on the upload route's own path, outside the CSRF middleware."""
    from specivo.core.middleware import CSRFMiddleware, RequestIDMiddleware
    from specivo.main import create_app

    app = create_app()
    order = [m.cls for m in app.user_middleware]
    entry = next(m for m in app.user_middleware if m.cls is CloseOnRefusalMiddleware)
    assert entry.kwargs["method"] == "POST"
    pattern: re.Pattern[str] = entry.kwargs["path"]
    # Outermost but the request ID (user_middleware lists the outermost first).
    assert order.index(RequestIDMiddleware) < order.index(CloseOnRefusalMiddleware) < order.index(CSRFMiddleware)
    sample = app.url_path_for("upload_media", project_key="ACME", number=12)
    assert pattern.fullmatch(sample), (pattern.pattern, sample)
