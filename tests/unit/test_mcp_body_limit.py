"""The MCP body cap (``specivo.mcp.body_limit``) at the ASGI level, with stand-ins for the apps behind it.

A declared length over the cap is refused with 413 before anything is read.
Otherwise nothing is read by the guard: an app that answers without reading
(the key check's 401) leaves the body unread, and an app that reads gets
413 once the body passes the cap, or 408 when it does not arrive in time,
instead of its own answer. A body within the cap reaches the app unchanged,
the largest transcript import included.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import anyio
import pytest

from specivo.mcp.body_limit import MCP_MAX_BODY_BYTES, BodyLimit
from specivo.mcp.tools.meeting_transcripts import MCP_TRANSCRIPT_MAX_BYTES

pytestmark = [pytest.mark.unit]


class _Reader:
    """Reads the whole body as the SDK does; answers 500 when the client goes away mid-body, else 200."""

    def __init__(self) -> None:
        self.ran = False
        self.body = b""

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        self.ran = True
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                await send({"type": "http.response.start", "status": 500, "headers": []})
                await send({"type": "http.response.body", "body": b"internal"})
                return
            self.body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


async def _key_check(scope: dict[str, Any], receive: Any, send: Any) -> None:
    """The transport's key check for a request without a valid key: 401, body never read."""
    await send({"type": "http.response.start", "status": 401, "headers": []})
    await send({"type": "http.response.body", "body": b""})


def _scope(method: str = "POST", length: int | None = None) -> dict[str, Any]:
    headers = [(b"content-type", b"application/json")]
    if length is not None:
        headers.append((b"content-length", str(length).encode()))
    return {"type": "http", "method": method, "path": "/", "headers": headers}


class _Client:
    """Sends *chunks* on request and records what the guard sent back."""

    def __init__(self, chunks: list[bytes], *, pause: float = 0.0) -> None:
        self.chunks = chunks
        self.pause = pause
        self.read = 0
        self.sent: list[dict[str, Any]] = []

    async def receive(self) -> dict[str, Any]:
        if self.read < len(self.chunks):
            if self.pause:
                await anyio.sleep(self.pause)
            self.read += 1
            more = self.read < len(self.chunks)
            return {"type": "http.request", "body": self.chunks[self.read - 1], "more_body": more}
        await anyio.sleep(0.3)  # a finished request: the peer stays connected a while, then leaves
        return {"type": "http.disconnect"}

    async def send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)

    @property
    def status(self) -> int:
        return int(self.sent[0]["status"])

    def error(self) -> dict[str, Any]:
        answer = json.loads(self.sent[1]["body"])
        assert answer["jsonrpc"] == "2.0" and answer["id"] is None and answer["error"]["code"] == -32600
        return answer["error"]


async def test_a_declared_length_over_the_limit_is_refused_before_anything_is_read() -> None:
    app, client = _Reader(), _Client([b"x" * 10])
    await BodyLimit(app)(_scope(length=MCP_MAX_BODY_BYTES + 1), client.receive, client.send)
    assert not app.ran and client.read == 0
    assert client.status == 413 and "larger than 4 MiB" in client.error()["message"]


@pytest.mark.parametrize("length", [None, 10, MCP_MAX_BODY_BYTES])
async def test_without_a_valid_key_the_body_is_never_read(length: int | None) -> None:
    """The key check answers first: a chunked or oversized body of an unauthenticated request stays unread."""
    client = _Client([b"x" * (1024 * 1024)] * 8)
    await BodyLimit(_key_check)(_scope(length=length), client.receive, client.send)
    assert client.status == 401 and client.read == 0 and len(client.sent) == 2


async def test_a_streamed_body_is_refused_once_it_passes_the_limit_and_the_rest_is_not_read() -> None:
    app, client = _Reader(), _Client([b"x" * (1024 * 1024)] * 4 + [b"y", b"never read"])
    await BodyLimit(app)(_scope(), client.receive, client.send)
    assert client.read == 5 and client.status == 413 and len(client.sent) == 2
    assert "larger than 4 MiB" in client.error()["message"]


async def test_a_body_that_lies_about_its_length_is_still_cut_at_the_limit() -> None:
    app, client = _Reader(), _Client([b"x" * (MCP_MAX_BODY_BYTES + 1)])
    await BodyLimit(app)(_scope(length=10), client.receive, client.send)
    assert client.status == 413 and app.body == b""


async def test_a_body_that_trickles_in_past_the_deadline_is_refused_with_408() -> None:
    app, client = _Reader(), _Client([b"{", b'"a"', b": 1}"], pause=0.2)
    with anyio.fail_after(5):
        await BodyLimit(app, deadline=0.3)(_scope(), client.receive, client.send)
    assert client.status == 408 and "not received in time" in client.error()["message"]
    assert client.read < 3


async def test_the_deadline_ends_with_the_body() -> None:
    """After a complete body the app may wait for the client's disconnect as long as it likes."""

    async def reads_then_waits(scope: dict[str, Any], receive: Any, send: Any) -> None:
        assert (await receive())["more_body"] is False
        assert (await receive())["type"] == "http.disconnect"  # 0.3 s later, past the deadline
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    client = _Client([b"{}"])
    await BodyLimit(reads_then_waits, deadline=0.1)(_scope(length=2), client.receive, client.send)
    assert client.status == 200


async def test_a_body_at_the_limit_reaches_the_app_unchanged() -> None:
    chunks = [b"a" * (MCP_MAX_BODY_BYTES - 3), b"bcd"]
    app, client = _Reader(), _Client(chunks)
    await BodyLimit(app)(_scope(length=MCP_MAX_BODY_BYTES), client.receive, client.send)
    assert app.body == b"".join(chunks) and client.status == 200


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
    app, client = _Reader(), _Client([body[: len(body) // 2], body[len(body) // 2 :]])
    await BodyLimit(app)(_scope(length=len(body)), client.receive, client.send)
    assert json.loads(app.body) == call and client.status == 200


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
async def test_requests_without_a_body_pass_through(method: str) -> None:
    app, client = _Reader(), _Client([])
    await BodyLimit(app)(_scope(method, length=MCP_MAX_BODY_BYTES * 2), client.receive, client.send)
    assert app.ran and client.status == 500  # the stand-in saw the peer leave: what matters is it ran


async def test_a_client_that_goes_away_mid_body_gets_the_apps_own_answer() -> None:
    app = _Reader()
    sent: list[dict[str, Any]] = []
    messages = iter([{"type": "http.request", "body": b"{", "more_body": True}, {"type": "http.disconnect"}])

    async def receive() -> dict[str, Any]:
        return next(messages)

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await BodyLimit(app)(_scope(), receive, send)
    assert sent[0]["status"] == 500  # no refusal of ours: the client left within the cap and in time


async def test_an_app_that_raises_on_the_refusal_is_not_an_error() -> None:
    """The SSE message post lets the "client went away" escape: the refusal is still sent, nothing is raised."""

    async def raises_on_disconnect(scope: dict[str, Any], receive: Any, send: Any) -> None:
        while (await receive())["type"] == "http.request":
            pass
        raise RuntimeError("client disconnected")

    client = _Client([b"x" * (1024 * 1024)] * 5)
    await BodyLimit(raises_on_disconnect)(_scope(), client.receive, client.send)
    assert client.status == 413 and len(client.sent) == 2


async def test_an_app_error_without_a_refusal_still_raises() -> None:
    async def broken(scope: dict[str, Any], receive: Any, send: Any) -> None:
        raise RuntimeError("broken")

    client = _Client([b"{}"])
    with pytest.raises(RuntimeError):
        await BodyLimit(broken)(_scope(length=2), client.receive, client.send)


class _SdkPostHandler:
    """Reads the body as the Streamable HTTP transport does, and logs a failed read the way it does."""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        from starlette.requests import Request

        try:
            if self.fail:
                raise RuntimeError("the app broke")
            await Request(scope, receive).body()
        except Exception:
            logging.getLogger("mcp.server.streamable_http").exception("Error handling POST request")
            await send({"type": "http.response.start", "status": 500, "headers": []})
            await send({"type": "http.response.body", "body": b"internal"})
            return
        await send({"type": "http.response.start", "status": 202, "headers": []})
        await send({"type": "http.response.body", "body": b""})


def _sdk_post_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "mcp.server.streamable_http"]


async def test_a_refused_body_leaves_no_sdk_traceback_in_the_log(caplog: pytest.LogCaptureFixture) -> None:
    client = _Client([b" " * (MCP_MAX_BODY_BYTES // 2)] * 3)
    with caplog.at_level(logging.DEBUG):
        await BodyLimit(_SdkPostHandler())(_scope(), client.receive, client.send)
    assert client.status == 413
    assert _sdk_post_records(caplog) == []


async def test_a_slow_body_leaves_no_sdk_traceback_in_the_log(caplog: pytest.LogCaptureFixture) -> None:
    client = _Client([b"{", b"}"], pause=0.2)
    with caplog.at_level(logging.DEBUG):
        await BodyLimit(_SdkPostHandler(), deadline=0.1)(_scope(), client.receive, client.send)
    assert client.status == 408
    assert _sdk_post_records(caplog) == []


async def test_a_post_that_fails_for_another_reason_is_still_logged(caplog: pytest.LogCaptureFixture) -> None:
    client = _Client([b"{}"])
    with caplog.at_level(logging.DEBUG):
        await BodyLimit(_SdkPostHandler(fail=True))(_scope(), client.receive, client.send)
    assert [r.getMessage() for r in _sdk_post_records(caplog)] == ["Error handling POST request"]


def test_the_filtered_record_is_the_one_the_sdk_logs() -> None:
    """The filter matches the SDK's own message and logger; a change in the SDK shows up here."""
    import inspect

    from mcp.server import streamable_http

    from specivo.mcp import body_limit

    assert streamable_http.logger.name == body_limit._SDK_POST_LOGGER
    source = inspect.getsource(streamable_http.StreamableHTTPServerTransport)
    assert f'logger.exception("{body_limit._SDK_POST_FAILED}")' in source
