"""Reading a transcript upload from a request, within the size limit, before anything parses it.

A transcript arrives as multipart (``file`` plus the option fields ``format``,
``mode``, ``offset_ms``, ``force_links``, ``force_redactions``) or as JSON (``content`` plus the same
options, see ``TranscriptContentIn``). The body is read as a stream and
refused with 413 ``transcript_too_large`` as soon as it passes its bound, by
its ``Content-Length`` first, so an oversized upload is never held in memory
or spooled to disk. The file itself (or the UTF-8 of ``content``) may be at
most ``MEETING_TRANSCRIPT_MAX_SIZE_MB``; the body bound adds room for the
multipart envelope, and for JSON the escaping of ``content`` (up to twice the
file size, as ``\\u0e01`` takes six bytes for three).

Callers run this after the access checks, so a reader who may not open the
meeting gets its 404 without the body being read, and after ending the
request's read transaction, so a slow upload holds no database connection.
A body that takes longer than ``TRANSCRIPT_BODY_READ_SECONDS`` is 408.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Mapping

import pydantic
from fastapi import Request
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from specivo.conversations.api import TranscriptUpload
from specivo.conversations.schemas.transcript import TranscriptContentIn, TranscriptOptions
from specivo.core.config import get_settings
from specivo.core.constants import TRANSCRIPT_BODY_READ_SECONDS, TRANSCRIPT_UPLOAD_OVERHEAD_BYTES
from specivo.core.exceptions import AppError, ValidationError
from specivo.core.i18n import gettext as _

CODE_TOO_LARGE = "transcript_too_large"
_OPTION_FIELDS = ("format", "mode", "offset_ms", "force_links", "force_redactions")
#: The single confirmation flag the two above replaced; refused by name so an old caller learns of the split.
_REPLACED_FIELD = "force"


def file_limit() -> int:
    """The largest transcript file accepted, in bytes."""
    return get_settings().meeting_transcript_max_size_mb * 1024 * 1024


def too_large() -> AppError:
    limit_mb = get_settings().meeting_transcript_max_size_mb
    return AppError(
        code=CODE_TOO_LARGE,
        message=_("The transcript is larger than %(mb)s MB.") % {"mb": limit_mb},
        status_code=413,
    )


def _check_declared(request: Request, bound: int) -> None:
    declared = request.headers.get("content-length")
    if declared is None:
        return
    try:
        size = int(declared)
    except ValueError as exc:
        raise ValidationError(_("Invalid Content-Length")) from exc
    if size > bound:
        raise too_large()


def replaced_force() -> ValidationError:
    """422 for the old ``force`` option: two flags confirm its two consequences now."""
    return ValidationError(
        _(
            "force was replaced: send force_links to replace linked passages, "
            "force_redactions to import over redactions."
        ),
        field=_REPLACED_FIELD,
    )


async def read_body(request: Request, bound: int) -> bytes:
    """The whole body, or 413 once it passes *bound* bytes (declared or actually sent), 408 when it is too slow."""
    _check_declared(request, bound)
    chunks: list[bytes] = []
    size = 0
    try:
        async with asyncio.timeout(TRANSCRIPT_BODY_READ_SECONDS):
            async for chunk in request.stream():
                size += len(chunk)
                if size > bound:
                    raise too_large()
                chunks.append(chunk)
    except TimeoutError as exc:
        raise AppError(
            code="request_timeout", message=_("The upload took too long; try again."), status_code=408
        ) from exc
    return b"".join(chunks)


def _options[M: TranscriptOptions](values: Mapping[str, object], model: type[M]) -> M:
    try:
        return model.model_validate(values)
    except pydantic.ValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or None
        raise ValidationError(str(first.get("msg", "Invalid value")), field=field) from exc


async def _once(body: bytes) -> AsyncGenerator[bytes]:
    yield body


async def _from_multipart(request: Request) -> TranscriptUpload:
    limit = file_limit()
    body = await read_body(request, limit + TRANSCRIPT_UPLOAD_OVERHEAD_BYTES)
    # One field more than the options: room for an old ``force``, refused by name below.
    parser = MultiPartParser(request.headers, _once(body), max_files=1, max_fields=len(_OPTION_FIELDS) + 1)
    try:
        form = await parser.parse()
    except MultiPartException as exc:
        raise ValidationError(_("The upload is not a valid multipart form"), field="file") from exc
    try:
        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            raise ValidationError(_("Send the transcript as the file field 'file'"), field="file")
        content = await upload.read(limit + 1)
        if len(content) > limit:
            raise too_large()
        if form.get(_REPLACED_FIELD) is not None:
            raise replaced_force()
        fields = {name: form.get(name) for name in _OPTION_FIELDS if isinstance(form.get(name), str) and form.get(name)}
        options = _options(fields, TranscriptOptions)
        return _upload(content, upload.filename, options)
    finally:
        await form.close()


async def _from_json(request: Request) -> TranscriptUpload:
    limit = file_limit()
    body = await read_body(request, 2 * limit + TRANSCRIPT_UPLOAD_OVERHEAD_BYTES)
    try:
        data = await asyncio.to_thread(json.loads, body)  # up to twice the file limit: off the event loop
    except (ValueError, RecursionError) as exc:
        raise ValidationError(_("The request body is not valid JSON")) from exc
    if not isinstance(data, dict):
        raise ValidationError(_("Send a JSON object with the transcript as 'content'"))
    if _REPLACED_FIELD in data:
        raise replaced_force()
    options = _options(data, TranscriptContentIn)
    content = options.content.encode("utf-8")
    if len(content) > limit:
        raise too_large()
    return _upload(content, options.filename, options)


def _upload(content: bytes, filename: str | None, options: TranscriptOptions) -> TranscriptUpload:
    return TranscriptUpload(
        content=content,
        filename=filename,
        format=options.format,
        mode=options.mode,
        offset_ms=options.offset_ms,
        force_links=options.force_links,
        force_redactions=options.force_redactions,
    )


async def read_upload(request: Request) -> TranscriptUpload:
    """The transcript and options of a multipart or JSON request; 413 over the limit, 415 for another body."""
    media = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if media == "multipart/form-data":
        return await _from_multipart(request)
    if media in ("application/json", ""):
        return await _from_json(request)
    raise AppError(
        code="unsupported_media_type",
        message=_("Send the transcript as multipart/form-data or application/json."),
        status_code=415,
    )
