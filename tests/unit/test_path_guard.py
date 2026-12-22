"""``ControlCharacterPathMiddleware``: paths with control characters are refused before anything matches them."""

from __future__ import annotations

import pytest
from starlette.types import Message, Receive, Scope, Send

from specivo.core.path_guard import ControlCharacterPathMiddleware, has_control_characters

pytestmark = [pytest.mark.unit]


class _Inner:
    def __init__(self) -> None:
        self.called = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.called = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})


async def _run(scope: Scope) -> tuple[_Inner, list[Message], int]:
    inner = _Inner()
    sent: list[Message] = []
    reads = 0

    async def receive() -> Message:
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": b"x" * 1024, "more_body": True}

    async def send(message: Message) -> None:
        sent.append(message)

    await ControlCharacterPathMiddleware(inner)(scope, receive, send)
    return inner, sent, reads


@pytest.mark.parametrize("char", ["\n", "\r", "\t", "\x00", "\x1f", "\x7f"])
async def test_a_path_with_a_control_character_is_400_and_closes_without_reading(char: str) -> None:
    path = f"/api/v1/projects/ACME/meetings/12/media/{char}"
    inner, sent, reads = await _run({"type": "http", "method": "POST", "path": path, "headers": []})
    assert not inner.called
    assert reads == 0
    assert sent[0]["status"] == 400
    assert (b"connection", b"close") in sent[0]["headers"]
    assert b"invalid_path" in sent[1]["body"]


@pytest.mark.parametrize(
    "path", ["/", "/api/v1/projects/ACME/meetings/12/media/", "/wiki/ACME/ภาษาไทย/", "/imported/jira/ABC-1 x/"]
)
async def test_other_paths_pass(path: str) -> None:
    inner, sent, _reads = await _run({"type": "http", "method": "GET", "path": path, "headers": []})
    assert inner.called
    assert sent[0]["status"] == 200
    assert not has_control_characters(path)


async def test_a_websocket_with_a_control_character_is_closed_before_accept() -> None:
    inner, sent, _reads = await _run({"type": "websocket", "path": "/ws/\n", "headers": []})
    assert not inner.called
    assert sent == [{"type": "websocket.close", "code": 1008}]


async def test_lifespan_passes() -> None:
    called: list[str] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        called.append(scope["type"])

    await ControlCharacterPathMiddleware(app)({"type": "lifespan"}, None, None)  # type: ignore[arg-type]
    assert called == ["lifespan"]


def test_the_guard_runs_before_every_path_matcher() -> None:
    """Just inside the request ID (so the refusal has the security headers), outside close-on-refusal and CSRF."""
    from specivo.core.close_on_refusal import CloseOnRefusalMiddleware
    from specivo.core.middleware import CSRFMiddleware, RequestIDMiddleware
    from specivo.main import create_app

    order = [m.cls for m in create_app().user_middleware]
    assert order[0] is RequestIDMiddleware
    assert order[1] is ControlCharacterPathMiddleware
    assert order.index(ControlCharacterPathMiddleware) < order.index(CloseOnRefusalMiddleware)
    assert order.index(CloseOnRefusalMiddleware) < order.index(CSRFMiddleware)
