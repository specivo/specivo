"""Bounded scan of an HTML form body for its ``csrf_token`` field.

The CSRF middleware runs before anything checks the caller, so a cookie of any
value is enough to reach this code. It therefore reads only the start of the
body: the token field must begin within the first :data:`SCAN_BOUND` bytes, and
only ``application/x-www-form-urlencoded`` and ``multipart/form-data`` bodies
are looked at. Specivo forms either render their hidden ``csrf_token`` input
first or get one prepended on submit by ``frontend/js/modules/csrf.js``; a form
sent with ``form.submit()`` skips that hook and must render the field first.
Requests sent by JavaScript (htmx, ``spFetch``, XHR uploads) carry the
``X-CSRF-Token`` header and never reach this scan.

The bound applies to what is looked at; the read itself stops at the first
message that reaches :data:`_READ_LIMIT`, so it can overshoot by one message of
the server's chunk size (about 64 KiB with uvicorn).

Whatever was read is handed back to the application unchanged, followed by the
rest of the body straight from the server.
"""

from __future__ import annotations

from urllib.parse import unquote_plus

from python_multipart.multipart import parse_options_header
from starlette.types import Message, Receive

# The token field must start within this many bytes of the body.
SCAN_BOUND = 64 * 1024
# Room after the bound for the rest of a field that starts just before it: a
# multipart part header plus the token (about 65 characters) fits easily.
_FIELD_SLACK = 1024
_READ_LIMIT = SCAN_BOUND + _FIELD_SLACK

_FIELD_NAME = "csrf_token"
_URLENCODED = "application/x-www-form-urlencoded"
_MULTIPART = "multipart/form-data"


def _parse_content_type(raw: bytes) -> tuple[str, dict[str, str]]:
    """The lower-cased media type and its parameters, parsed as Starlette's form parser does."""
    media_type, params = parse_options_header(raw)
    return media_type.decode("latin-1").lower(), {k.decode("latin-1"): v.decode("latin-1") for k, v in params.items()}


async def _read_prefix(receive: Receive) -> tuple[bytes, bool]:
    """Read the body until at least :data:`_READ_LIMIT` bytes or its end; return the bytes and whether more follows."""
    parts: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] != "http.request":
            # Client gone. Report the body as unfinished so the replay hands the
            # application the disconnect from *receive*, not a short complete body.
            return b"".join(parts), True
        chunk = message.get("body", b"")
        if chunk:
            parts.append(chunk)
            size += len(chunk)
        more = bool(message.get("more_body", False))
        if not more or size >= _READ_LIMIT:
            return b"".join(parts), more


def _urlencoded_token(window: bytes, complete: bool) -> str:
    """The first ``csrf_token`` value in a urlencoded *window*, if its field starts within the bound and is whole."""
    offset = 0
    pairs = window.split(b"&")
    for index, pair in enumerate(pairs):
        if offset >= SCAN_BOUND:
            break
        is_last = index == len(pairs) - 1
        if is_last and not complete:
            # The pair may be cut off mid-value by the read limit.
            break
        name, _, value = pair.partition(b"=")
        if unquote_plus(name.decode("latin-1")) == _FIELD_NAME:
            return unquote_plus(value.decode("latin-1"))
        offset += len(pair) + 1
    return ""


def _part_is_token(headers: bytes) -> bool:
    """Whether a multipart part's header block names it ``csrf_token`` (and it is not a file)."""
    for line in headers.split(b"\r\n"):
        name, _, value = line.partition(b":")
        if name.strip().lower() != b"content-disposition":
            continue
        _, params = _parse_content_type(value)
        return params.get("name") == _FIELD_NAME and "filename" not in params
    return False


def _multipart_token(window: bytes, boundary: str) -> str:
    """The value of the first part named ``csrf_token`` that starts within the bound and ends within *window*."""
    if not boundary:
        return ""
    delimiter = b"\r\n--" + boundary.encode("latin-1")
    # The first delimiter has no leading CRLF; prepend one so every delimiter looks the same.
    data = b"\r\n" + window
    position = data.find(delimiter)
    while position != -1 and position < SCAN_BOUND:
        part_start = position + len(delimiter)
        if data[part_start : part_start + 2] == b"--":
            return ""  # closing delimiter
        headers_end = data.find(b"\r\n\r\n", part_start)
        if headers_end == -1:
            return ""
        next_delimiter = data.find(delimiter, headers_end)
        if next_delimiter == -1:
            return ""
        if _part_is_token(data[part_start:headers_end]):
            return data[headers_end + 4 : next_delimiter].decode("utf-8", errors="replace").strip()
        position = next_delimiter
    return ""


def _replaying(prefix: bytes, more: bool, receive: Receive) -> Receive:
    """A receive callable that yields *prefix* first, then defers to *receive* for the rest."""
    replayed = False

    async def replay_receive() -> Message:
        nonlocal replayed
        if not replayed:
            replayed = True
            return {"type": "http.request", "body": prefix, "more_body": more}
        return await receive()

    return replay_receive


async def extract_form_token(receive: Receive, headers: dict[bytes, bytes]) -> tuple[str, Receive]:
    """The ``csrf_token`` field of a form body, and a receive callable that replays what was read.

    Returns ``""`` and the untouched *receive* for any content type other than
    urlencoded or multipart form data: such a request must send the header, and
    its body is never read. For form bodies at most about :data:`SCAN_BOUND`
    bytes are read; a token field that starts later is not found.
    """
    media_type, params = _parse_content_type(headers.get(b"content-type", b""))
    if media_type not in (_URLENCODED, _MULTIPART):
        return "", receive

    prefix, more = await _read_prefix(receive)
    if media_type == _URLENCODED:
        token = _urlencoded_token(prefix, complete=not more)
    else:
        token = _multipart_token(prefix, params.get("boundary", ""))
    return token, _replaying(prefix, more, receive)
