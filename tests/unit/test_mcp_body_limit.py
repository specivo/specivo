"""The MCP body cap (``specivo.mcp.body_limit``) at the ASGI level, with a stand-in for the MCP app.

A body over the limit is refused with 413 before the app behind it runs (and,
with a ``Content-Length``, before a byte is read); a body within it reaches
the app unchanged, the largest transcript import included.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from specivo.mcp.body_limit import MCP_MAX_BODY_BYTES, BodyLimit
from specivo.mcp.tools.meeting_transcripts import MCP_TRANSCRIPT_MAX_BYTES

pytestmark = [pytest.mark.unit]


class _App:
    """Records whether it ran and the body it read."""

    def __init__(self) -> None:
        self.ran = False
        self.body = b""

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        self.ran = True
        while True:
            message = await receive()
            self.body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def _scope(method: str = "POST", length: int | None = None) -> dict[str, Any]:
    headers = [(b"content-type", b"application/json")]
    if length is not None:
        headers.append((b"content-length", str(length).encode()))
    return {"type": "http", "method": method, "path": "/", "headers": headers}


async def _run(scope: dict[str, Any], chunks: list[bytes]) -> tuple[_App, list[dict[str, Any]], int]:
    """Run the guard over *chunks*; returns the app, what was sent and how many chunks were read."""
    app = _App()
    sent: list[dict[str, Any]] = []
    read = 0

    async def receive() -> dict[str, Any]:
        nonlocal read
        if read < len(chunks):
            read += 1
            return {"type": "http.request", "body": chunks[read - 1], "more_body": read < len(chunks)}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await BodyLimit(app)(scope, receive, send)
    return app, sent, read


def _refused(sent: list[dict[str, Any]]) -> dict[str, Any]:
    assert sent[0]["status"] == 413
    answer = json.loads(sent[1]["body"])
    assert answer["jsonrpc"] == "2.0" and answer["id"] is None and answer["error"]["code"] == -32600
    return answer


async def test_a_declared_length_over_the_limit_is_refused_before_anything_is_read() -> None:
    app, sent, read = await _run(_scope(length=MCP_MAX_BODY_BYTES + 1), [b"x" * 10])
    assert not app.ran and read == 0
    assert "larger than 4 MiB" in _refused(sent)["error"]["message"]


async def test_a_streamed_body_is_refused_once_it_passes_the_limit_and_the_rest_is_not_read() -> None:
    chunk = b"x" * (1024 * 1024)
    app, sent, read = await _run(_scope(), [chunk] * 4 + [b"y", b"never read"])
    assert not app.ran and read == 5
    _refused(sent)


async def test_a_body_that_lies_about_its_length_is_still_cut_at_the_limit() -> None:
    app, sent, _read = await _run(_scope(length=10), [b"x" * (MCP_MAX_BODY_BYTES + 1)])
    assert not app.ran
    _refused(sent)


async def test_a_body_at_the_limit_reaches_the_app_unchanged() -> None:
    chunks = [b"a" * (MCP_MAX_BODY_BYTES - 3), b"bcd"]
    app, sent, _read = await _run(_scope(length=MCP_MAX_BODY_BYTES), chunks)
    assert app.ran and app.body == b"".join(chunks)
    assert sent[0]["status"] == 200


async def test_the_largest_transcript_import_fits_even_when_every_character_is_escaped() -> None:
    """1 MiB of Thai text, sent as ``\\uXXXX`` escapes (as ``json.dumps`` does by default), with the call around it."""
    thai = "การประชุม"  # 3 bytes a character in UTF-8, 6 as an escape
    text = (thai * (MCP_TRANSCRIPT_MAX_BYTES // len(thai.encode())))[: MCP_TRANSCRIPT_MAX_BYTES // 3]
    assert len(text.encode()) <= MCP_TRANSCRIPT_MAX_BYTES
    call = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {
            "name": "specivo_import_transcript",
            "arguments": {"ref": "meeting:ACME/1", "content": f'Nok: "{text}"\n', "dry_run": False},
        },
    }
    body = json.dumps(call).encode()
    assert len(body) > 2 * 1024 * 1024
    app, sent, _read = await _run(_scope(length=len(body)), [body[: len(body) // 2], body[len(body) // 2 :]])
    assert app.ran and json.loads(app.body) == call
    assert sent[0]["status"] == 200


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
async def test_requests_without_a_body_pass_through(method: str) -> None:
    app, sent, read = await _run(_scope(method, length=MCP_MAX_BODY_BYTES * 2), [])
    assert app.ran and read == 0 and sent[0]["status"] == 200


async def test_a_client_that_goes_away_mid_body_gets_no_answer_and_the_app_never_runs() -> None:
    app = _App()
    sent: list[dict[str, Any]] = []
    messages = iter([{"type": "http.request", "body": b"{", "more_body": True}, {"type": "http.disconnect"}])

    async def receive() -> dict[str, Any]:
        return next(messages)

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await BodyLimit(app)(_scope(), receive, send)
    assert not app.ran and sent == []
