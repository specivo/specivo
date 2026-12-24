"""The CSRF middleware reads at most the start of a form body while it looks for the ``csrf_token`` field."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import quote

import pytest
from starlette.types import Message, Receive, Scope, Send

from specivo.core.csrf_form import SCAN_BOUND, extract_form_token
from specivo.core.middleware import CSRFMiddleware

pytestmark = [pytest.mark.unit]

_CHUNK = 8 * 1024
_BIG = 5 * 1024 * 1024
_BOUNDARY = "sp-test-boundary"
_UPLOAD_PATH = "/api/v1/uploads/media/"


class _Body:
    """A request body delivered in fixed-size chunks, counting what the middleware pulls."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.calls = 0
        self.sent = 0

    async def receive(self) -> Message:
        self.calls += 1
        if self.sent >= len(self.data) and self.calls > 1:
            return {"type": "http.disconnect"}
        chunk = self.data[self.sent : self.sent + _CHUNK]
        self.sent += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": self.sent < len(self.data)}


class _App:
    """Reads the whole body it is given and answers 200."""

    def __init__(self) -> None:
        self.body: bytes | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        parts: list[bytes] = []
        while True:
            message = await receive()
            parts.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        self.body = b"".join(parts)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})


async def _post(
    data: bytes, content_type: str, *, header_token: str | None = None, path: str = "/issues/new/"
) -> tuple[int, _Body, _App]:
    """POST *data* through the middleware with a valid session and CSRF cookie; return status, body and app."""
    app = _App()
    middleware = CSRFMiddleware(app, header_only=re.compile(re.escape(_UPLOAD_PATH)))
    headers = [
        (b"cookie", f"access_token=session; csrf_token={_TOKEN}".encode()),
        (b"content-type", content_type.encode()),
        (b"content-length", str(len(data)).encode()),
    ]
    if header_token is not None:
        headers.append((b"x-csrf-token", header_token.encode()))
    scope: Scope = {"type": "http", "method": "POST", "path": path, "headers": headers}
    body = _Body(data)
    statuses: list[int] = []

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    await middleware(scope, body.receive, send)
    return statuses[0], body, app


def _make_token() -> str:
    async def _noop(scope: Scope, receive: Receive, send: Send) -> None:  # pragma: no cover - never called
        pass

    return CSRFMiddleware(_noop)._generate_token()


_TOKEN = _make_token()


def _urlencoded(fields: list[tuple[str, str]]) -> bytes:
    return "&".join(f"{quote(k)}={quote(v)}" for k, v in fields).encode()


def _multipart(parts: list[tuple[str, bytes, str | None]]) -> bytes:
    """A multipart body from (name, value, filename) triples."""
    out = b""
    for name, value, filename in parts:
        disposition = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename else "")
        out += f"--{_BOUNDARY}\r\nContent-Disposition: {disposition}\r\n".encode()
        if filename:
            out += b"Content-Type: application/octet-stream\r\n"
        out += b"\r\n" + value + b"\r\n"
    return out + f"--{_BOUNDARY}--\r\n".encode()


_FORM = "application/x-www-form-urlencoded"
_MULTIPART = f"multipart/form-data; boundary={_BOUNDARY}"


def _read_at_most_the_bound(body: _Body) -> None:
    assert body.sent <= SCAN_BOUND + 1024 + _CHUNK, f"read {body.sent} bytes"


async def test_large_urlencoded_body_without_token_is_refused_after_reading_only_the_start():
    data = _urlencoded([("description", "x" * _BIG)])
    status, body, app = await _post(data, _FORM)
    assert status == 403
    assert app.body is None
    _read_at_most_the_bound(body)


async def test_large_multipart_body_without_token_is_refused_after_reading_only_the_start():
    data = _multipart([("file", b"\0" * _BIG, "big.bin")])
    status, body, app = await _post(data, _MULTIPART)
    assert status == 403
    assert app.body is None
    _read_at_most_the_bound(body)


async def test_urlencoded_token_past_the_bound_is_refused():
    data = _urlencoded([("description", "x" * (SCAN_BOUND + 10)), ("csrf_token", _TOKEN)])
    status, body, _ = await _post(data, _FORM)
    assert status == 403
    _read_at_most_the_bound(body)


async def test_multipart_token_past_the_bound_is_refused():
    data = _multipart([("file", b"a" * (SCAN_BOUND + 10), "a.txt"), ("csrf_token", _TOKEN.encode(), None)])
    status, body, _ = await _post(data, _MULTIPART)
    assert status == 403
    _read_at_most_the_bound(body)


async def test_urlencoded_token_first_passes_and_the_app_gets_the_whole_body():
    data = _urlencoded([("csrf_token", _TOKEN), ("description", "y" * _BIG)])
    status, _, app = await _post(data, _FORM)
    assert status == 200
    assert app.body == data


async def test_multipart_token_first_passes_and_the_app_gets_the_whole_body():
    data = _multipart([("csrf_token", _TOKEN.encode(), None), ("file", b"\1" * _BIG, "big.bin")])
    status, _, app = await _post(data, _MULTIPART)
    assert status == 200
    assert app.body == data


async def test_small_urlencoded_form_with_token_last_still_passes():
    data = _urlencoded([("subject", "Printer on floor 2"), ("csrf_token", _TOKEN)])
    status, _, app = await _post(data, _FORM)
    assert status == 200
    assert app.body == data


async def test_multipart_token_starting_just_before_the_bound_passes():
    # Pad so the csrf_token part starts 30 bytes before the bound and ends past it.
    def build(pad: int) -> bytes:
        return _multipart(
            [("note", b"n" * pad, None), ("csrf_token", _TOKEN.encode(), None), ("file", b"z" * _BIG, "z")]
        )

    marker = f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="csrf_token"'.encode()
    data = build(SCAN_BOUND - 30 - build(0).find(marker))
    assert data.find(marker) == SCAN_BOUND - 30
    assert data.find(_TOKEN.encode()) + len(_TOKEN) > SCAN_BOUND
    status, _, app = await _post(data, _MULTIPART)
    assert status == 200
    assert app.body == data


async def test_file_part_named_csrf_token_does_not_count():
    data = _multipart([("csrf_token", _TOKEN.encode(), "token.txt")])
    status, _, _ = await _post(data, _MULTIPART)
    assert status == 403


async def test_token_text_inside_a_file_does_not_count():
    payload = f'Content-Disposition: form-data; name="csrf_token"\r\n\r\n{_TOKEN}\r\n'.encode()
    data = _multipart([("file", payload, "notes.txt")])
    status, _, _ = await _post(data, _MULTIPART)
    assert status == 403


@pytest.mark.parametrize("content_type", ["application/json", "text/plain", "application/octet-stream", ""])
async def test_other_content_types_without_header_are_refused_unread(content_type: str):
    data = b'{"csrf_token": "%s"}' % _TOKEN.encode()
    status, body, app = await _post(data, content_type)
    assert status == 403
    assert body.calls == 0
    assert app.body is None


async def test_media_type_is_matched_exactly_not_as_a_substring():
    data = _urlencoded([("csrf_token", _TOKEN)])
    status, body, _ = await _post(data, "text/plain; x=application/x-www-form-urlencoded")
    assert status == 403
    assert body.calls == 0


async def test_header_token_passes_without_reading_the_body():
    data = b'{"subject": "Printer"}'
    status, body, app = await _post(data, "application/json", header_token=_TOKEN)
    assert status == 200
    assert app.body == data
    assert body.sent == len(data)


async def test_header_only_path_never_reads_the_body():
    data = _urlencoded([("csrf_token", _TOKEN)])
    status, body, _ = await _post(data, _FORM, path=_UPLOAD_PATH)
    assert status == 403
    assert body.calls == 0


async def test_header_only_path_with_header_passes():
    data = _multipart([("file", b"\2" * _BIG, "rec.webm")])
    status, _, app = await _post(data, _MULTIPART, header_token=_TOKEN, path=_UPLOAD_PATH)
    assert status == 200
    assert app.body == data


# --- The bound applies inside the read window, not only to what is never read ---


async def test_urlencoded_token_just_past_the_bound_inside_the_window_is_refused():
    lead = "description="
    pad = SCAN_BOUND + 100 - len(lead) - 1  # "&" before the token field
    data = _urlencoded([("description", "x" * pad), ("csrf_token", _TOKEN), ("rest", "r" * _BIG)])
    assert data.find(b"csrf_token=") == SCAN_BOUND + 100
    status, _, app = await _post(data, _FORM)
    assert status == 403
    assert app.body is None


async def test_multipart_token_just_past_the_bound_inside_the_window_is_refused():
    def build(pad: int) -> bytes:
        return _multipart(
            [("note", b"n" * pad, None), ("csrf_token", _TOKEN.encode(), None), ("file", b"z" * _BIG, "z")]
        )

    marker = f'--{_BOUNDARY}\r\nContent-Disposition: form-data; name="csrf_token"'.encode()
    data = build(SCAN_BOUND + 100 - build(0).find(marker))
    assert data.find(marker) == SCAN_BOUND + 100
    status, _, app = await _post(data, _MULTIPART)
    assert status == 403
    assert app.body is None


# --- Replay ---


def _source(messages: list[Message]) -> Receive:
    queue = list(messages)

    async def receive() -> Message:
        return queue.pop(0)

    return receive


async def test_replay_hands_over_to_the_original_receive_after_a_complete_body():
    after = {"type": "http.disconnect", "marker": "from-server"}
    body = f"csrf_token={_TOKEN}&a=1".encode()
    source = _source([{"type": "http.request", "body": body, "more_body": False}, after])
    token, replay = await extract_form_token(source, {b"content-type": _FORM.encode()})
    assert token == _TOKEN
    assert await replay() == {"type": "http.request", "body": body, "more_body": False}
    assert await replay() is after


async def test_disconnect_during_the_scan_replays_the_prefix_as_unfinished():
    prefix = f"csrf_token={_TOKEN}&a=1".encode()
    source = _source(
        [
            {"type": "http.request", "body": prefix, "more_body": True},
            {"type": "http.disconnect"},
            {"type": "http.disconnect"},
        ]
    )
    _, replay = await extract_form_token(source, {b"content-type": _FORM.encode()})
    first = await replay()
    assert first["body"] == prefix
    assert first["more_body"] is True
    assert (await replay())["type"] == "http.disconnect"


async def test_quoted_boundary_with_a_semicolon_is_parsed_like_starlette():
    boundary = "a;b"
    data = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="csrf_token"\r\n\r\n{_TOKEN}\r\n--{boundary}--\r\n'
    ).encode()
    status, _, app = await _post(data, f'multipart/form-data; boundary="{boundary}"')
    assert status == 200
    assert app.body == data


# --- Templates ---

_TEMPLATES = Path(__file__).resolve().parents[2] / "specivo" / "templates"
_MULTIPART_FORM = re.compile(r"<form\b[^>]*enctype=\"multipart/form-data\"[^>]*>(.*?)</form>", re.S | re.I)
_FIELD = re.compile(r"<(?:input|textarea|select)\b[^>]*>|\{%\s*include|\{\{\s*[\w.]+\(", re.I)


def test_every_plain_multipart_form_renders_its_token_as_the_first_field():
    """A multipart form sent without htmx must carry the token before any other field."""
    checked = 0
    for template in _TEMPLATES.rglob("*.html"):
        for match in _MULTIPART_FORM.finditer(template.read_text()):
            opening = template.read_text()[match.start() : match.start(1)]
            if re.search(r"hx-(post|put|patch)", opening):
                continue  # htmx sends the X-CSRF-Token header
            first = _FIELD.search(match.group(1))
            assert first and 'name="csrf_token"' in first.group(0), (
                f"{template.name}: csrf_token is not the first field"
            )
            checked += 1
    assert checked >= 2
