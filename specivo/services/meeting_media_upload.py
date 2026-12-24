"""Receiving a meeting's audio or video upload: streamed to the attachments directory, sniffed, within its limit.

The body is a ``multipart/form-data`` form with the file in the field
``file``; other fields are read and ignored (64 KiB at most). It is parsed
as it arrives and the file part written straight to a ``.part`` file in the
attachments directory, hashed on the way, so a 500 MB recording is never
held in memory, spooled to a temporary directory or written twice.

Refusals, each leaving nothing on disk:

- 413 ``media_too_large`` when ``Content-Length`` says the body is larger than
  ``MEETING_MEDIA_MAX_SIZE_MB`` plus the envelope, as soon as the file passes
  that limit or the body passes that bound while it arrives (chunked, or a
  ``Content-Length`` that lies), or when a part has more than 8 headers or
  more than 8 KiB of them;
- 415 ``media_type_not_allowed`` as soon as the first bytes show it is not
  an accepted audio or video container (``meeting_media_types.sniff``),
  whatever its name or declared type; 415 ``unsupported_media_type`` for a
  body that is not multipart;
- 422 for a broken or cut-off form, no ``file`` part, more than one, or an empty file;
- 413 ``media_quota_exceeded`` as soon as the file passes the room left in
  the project's quota (*room*, from ``meeting_media_limits.admit``);
- 507 ``insufficient_storage`` as soon as the attachments volume has less
  than ``MEETING_MEDIA_MIN_FREE_GB`` free (checked after each batch of about
  1 MiB is written, off the event loop);
- 408 ``request_timeout`` when the body pauses for longer than
  ``MEETING_MEDIA_BODY_IDLE_SECONDS``, brings less than
  ``MEETING_MEDIA_MIN_BYTES_PER_SECOND`` over a window of
  ``MEETING_MEDIA_RATE_WINDOW_SECONDS``, or has not ended by its deadline
  (``meeting_media_pace``).

Callers run the access checks first and end the read transaction, so a
reader who may not open the meeting gets its 404 before any byte of the
body is read, and a slow upload holds no database connection. The caller
owns the result: until the attachment row that takes it over
(``meeting_media_store.adopt_file``) is committed, it removes the file with
:meth:`ReceivedMedia.discard` on any failure.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import IO

from fastapi import Request
from python_multipart.multipart import MultipartParser, parse_options_header

from specivo.core.config import get_settings
from specivo.core.constants import MEETING_MEDIA_BODY_IDLE_SECONDS, MEETING_MEDIA_UPLOAD_OVERHEAD_BYTES
from specivo.core.exceptions import AppError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.services.meeting_media_limits import check_free_space, quota_exceeded, reserve_bytes
from specivo.services.meeting_media_pace import UploadPace, deadline_seconds, timed_out
from specivo.services.meeting_media_types import EXTENSIONS, SNIFF_BYTES, sniff

CODE_TOO_LARGE = "media_too_large"
CODE_TYPE_NOT_ALLOWED = "media_type_not_allowed"
FILE_FIELD = "file"
#: Names of the files an upload is received into (``meeting_media_store.sweep_stale_parts`` removes stale ones).
PART_PREFIX = ".media-"
_FILENAME_MAX = 255
#: Headers of one part: at most this many, and this many bytes together (413 beyond).
MAX_PART_HEADERS = 8
MAX_PART_HEADER_BYTES = 8 * 1024
# The parser runs in a thread once per this many bytes of body.
_WRITE_BATCH_BYTES = 1024 * 1024
# The parser's own header limits, set loose so the bounds above (413) always decide first.
_PARSER_HEADER_COUNT = 64
_PARSER_HEADER_SIZE = 64 * 1024
# The clock the rate window and the deadline are measured on (tests replace it).
_clock = time.monotonic


def file_limit() -> int:
    """The largest media file accepted, in bytes."""
    return get_settings().meeting_media_max_size_mb * 1024 * 1024


def too_large() -> AppError:
    return AppError(
        code=CODE_TOO_LARGE,
        message=_("The recording is larger than %(mb)s MB.") % {"mb": get_settings().meeting_media_max_size_mb},
        status_code=413,
    )


def type_not_allowed() -> AppError:
    return AppError(
        code=CODE_TYPE_NOT_ALLOWED,
        message=_("Upload an MP3, M4A, MP4, Ogg, WAV or WebM recording."),
        status_code=415,
    )


def _clean_filename(raw: str | None, content_type: str) -> str:
    """The client's file name without directories, with the extension of *content_type*; at most 255 characters."""
    name = PureWindowsPath(PurePosixPath(raw or "").name).name.strip()
    name = "".join(ch for ch in name if ch.isprintable())
    # The extension is the sniffed type's, never the client's: "Save as" must not offer page.html.
    extension = EXTENSIONS[content_type]
    stem = PurePosixPath(name).stem.strip() or "recording"
    return stem[: _FILENAME_MAX - len(extension)] + extension


@dataclass
class ReceivedMedia:
    """A media file received into the attachments directory, not yet attached to anything."""

    path: Path
    filename: str = ""
    content_type: str = ""
    filesize: int = 0
    sha256: str = ""

    def discard(self) -> None:
        """Remove the file (wherever it was moved to), as long as no committed row refers to it."""
        self.path.unlink(missing_ok=True)


@dataclass
class _Part:
    headers: dict[bytes, bytes] = field(default_factory=dict)
    name: str | None = None
    is_file: bool = False


class _Receiver:
    """The multipart callbacks: the ``file`` part goes to *out*, sniffed on its first bytes, counted and hashed."""

    def __init__(self, out: IO[bytes], limit: int, room: int | None) -> None:
        self.out = out
        self.limit = limit
        self.room = room
        self.digest = hashlib.sha256()
        self.size = 0
        self.other_bytes = 0
        self.head = b""
        self.content_type: str | None = None
        self.declared: str | None = None
        self.filename: str | None = None
        self.files = 0
        self.part = _Part()
        self.header_bytes = 0
        self.complete = False
        self._field = b""
        self._value = b""

    def callbacks(self) -> dict[str, object]:
        return {
            "on_part_begin": self._part_begin,
            "on_header_field": self._header_field,
            "on_header_value": self._header_value,
            "on_header_end": self._header_end,
            "on_headers_finished": self._headers_finished,
            "on_part_data": self._part_data,
            "on_part_end": self._part_end,
            "on_end": self._end,
        }

    def _end(self) -> None:
        self.complete = True

    def _part_begin(self) -> None:
        self.part = _Part()
        self._field = self._value = b""
        self.header_bytes = 0

    def _count_header(self, size: int) -> None:
        # Every byte of a part's headers counts, before it is kept: memory stays bounded.
        self.header_bytes += size
        if self.header_bytes > MAX_PART_HEADER_BYTES:
            raise too_large()

    def _header_field(self, data: bytes, start: int, end: int) -> None:
        self._count_header(end - start)
        self._field += data[start:end]

    def _header_value(self, data: bytes, start: int, end: int) -> None:
        self._count_header(end - start)
        self._value += data[start:end]

    def _header_end(self) -> None:
        if len(self.part.headers) >= MAX_PART_HEADERS:
            raise too_large()
        self.part.headers[self._field.lower()] = self._value
        self._field = self._value = b""

    def _headers_finished(self) -> None:
        _disposition, options = parse_options_header(self.part.headers.get(b"content-disposition", b""))
        name = options.get(b"name")
        self.part.name = name.decode("latin-1") if name is not None else None
        self.part.is_file = self.part.name == FILE_FIELD
        if not self.part.is_file:
            return
        self.files += 1
        if self.files > 1:
            raise ValidationError(_("Send one recording per request"), field=FILE_FIELD)
        raw_name = options.get(b"filename")
        self.filename = raw_name.decode("utf-8", "replace") if raw_name is not None else None
        self.declared = self.part.headers.get(b"content-type", b"").decode("latin-1")

    def _part_data(self, data: bytes, start: int, end: int) -> None:
        chunk = data[start:end]
        if not self.part.is_file:
            self.other_bytes += len(chunk)
            if self.other_bytes > MEETING_MEDIA_UPLOAD_OVERHEAD_BYTES:
                raise too_large()
            return
        self.size += len(chunk)
        if self.size > self.limit:
            raise too_large()
        if self.room is not None and self.size > self.room:
            raise quota_exceeded()
        if self.content_type is None:
            self.head += chunk[: SNIFF_BYTES - len(self.head)]
            if len(self.head) >= SNIFF_BYTES:
                self._sniff()
        self.digest.update(chunk)
        self.out.write(chunk)

    def _part_end(self) -> None:
        if self.part.is_file and self.content_type is None and self.size > 0:
            self._sniff()

    def _sniff(self) -> None:
        found = sniff(self.head, self.declared)
        if found is None:
            raise type_not_allowed()
        self.content_type = found


def _boundary(request: Request) -> bytes:
    content_type = request.headers.get("content-type") or ""
    media, options = parse_options_header(content_type)
    if media.lower() != b"multipart/form-data":
        raise AppError(
            code="unsupported_media_type",
            message=_("Send the recording as multipart/form-data with the file in 'file'."),
            status_code=415,
        )
    boundary = options.get(b"boundary")
    if not boundary:
        raise ValidationError(_("The upload is not a valid multipart form"), field=FILE_FIELD)
    return boundary


def _check_declared(request: Request, bound: int) -> int | None:
    """The declared ``Content-Length`` (None without one); 413 above *bound*."""
    declared = request.headers.get("content-length")
    if declared is None:
        return None
    try:
        size = int(declared)
    except ValueError as exc:
        raise ValidationError(_("Invalid Content-Length")) from exc
    if size < 0:
        raise ValidationError(_("Invalid Content-Length"))
    if size > bound:
        raise too_large()
    return size


async def _chunks(body: AsyncIterator[bytes], bound: int, deadline: float) -> AsyncIterator[bytes]:
    """The body's chunks, refused with 413 or 408 as they arrive.

    413 once more than *bound* bytes arrived, with or without a
    ``Content-Length`` (true or not). 408 when the next chunk takes longer
    than ``MEETING_MEDIA_BODY_IDLE_SECONDS``, when the body is slower than
    the window rule allows, or when it has not ended *deadline* seconds
    after it started (``meeting_media_pace``): a trickle cannot hold the
    connection, the upload slot and the file open for long.
    """
    stream = body.__aiter__()
    pace = UploadPace(_clock(), deadline)
    while True:
        left = pace.remaining(_clock())
        try:
            async with asyncio.timeout(min(MEETING_MEDIA_BODY_IDLE_SECONDS, left)):
                chunk = await anext(stream)
        except StopAsyncIteration:
            return
        except TimeoutError as exc:
            if left < MEETING_MEDIA_BODY_IDLE_SECONDS:
                raise pace.late() from exc
            raise timed_out(_("The upload paused for too long; try again.")) from exc
        if pace.received + len(chunk) > bound:
            raise too_large()
        pace.arrived(_clock(), len(chunk))
        yield chunk


async def _batches(chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """The chunks joined into pieces of about 1 MiB, so the parser runs off the event loop once per MiB.

    Joined in one buffer, not kept as a list: a body of tiny chunks costs no more memory than a MiB.
    """
    pending = bytearray()
    async for chunk in chunks:
        pending += chunk
        if len(pending) >= _WRITE_BATCH_BYTES:
            yield bytes(pending)
            pending.clear()
    if pending:
        yield bytes(pending)


async def _parse_into(
    request: Request, out: IO[bytes], directory: Path, limit: int, room: int | None, deadline: float
) -> _Receiver:
    receiver = _Receiver(out, limit, room)
    watch_space = reserve_bytes() > 0
    bound = limit + MEETING_MEDIA_UPLOAD_OVERHEAD_BYTES
    try:
        parser = MultipartParser(
            _boundary(request),
            receiver.callbacks(),  # type: ignore[arg-type]
            max_size=bound,
            max_header_count=_PARSER_HEADER_COUNT,
            max_header_size=_PARSER_HEADER_SIZE,
        )
        async for piece in _batches(_chunks(request.stream(), bound, deadline)):
            # The callbacks write to disk: off the event loop.
            await asyncio.to_thread(parser.write, piece)
            if watch_space:
                # Other uploads and other writers share the volume: stop before it runs out.
                await asyncio.to_thread(check_free_space, directory, 0)
        parser.finalize()
    except AppError:
        raise
    except Exception as exc:  # the parser's own errors on a malformed body or boundary
        raise ValidationError(_("The upload is not a valid multipart form"), field=FILE_FIELD) from exc
    return receiver


async def receive(request: Request, upload_dir: Path, *, room: int | None = None) -> ReceivedMedia:
    """Receive the request's ``file`` into *upload_dir*; see the module docstring for the refusals.

    *room* is the most the file may take within the project's quota (None: no quota).
    """
    limit = file_limit()
    bound = limit + MEETING_MEDIA_UPLOAD_OVERHEAD_BYTES
    deadline = deadline_seconds(bound, _check_declared(request, bound))
    await asyncio.to_thread(upload_dir.mkdir, parents=True, exist_ok=True)
    received = ReceivedMedia(path=upload_dir / f"{PART_PREFIX}{uuid.uuid4().hex}.part")
    try:
        with received.path.open("wb") as out:
            receiver = await _parse_into(request, out, upload_dir, limit, room, deadline)
        if not receiver.complete:
            raise ValidationError(_("The upload ended before the form did"), field=FILE_FIELD)
        if receiver.files == 0:
            raise ValidationError(_("Send the recording as the file field 'file'"), field=FILE_FIELD)
        if receiver.size == 0 or receiver.content_type is None:
            raise ValidationError(_("The recording is empty"), field=FILE_FIELD)
    except BaseException:
        received.discard()
        raise
    received.content_type = receiver.content_type
    received.filename = _clean_filename(receiver.filename, receiver.content_type)
    received.filesize = receiver.size
    received.sha256 = receiver.digest.hexdigest()
    return received
