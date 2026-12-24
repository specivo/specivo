"""The import dialog's form: a transcript file or pasted text, and how to import it.

The dialog (``pages/meetings/_import.html``) posts ``multipart/form-data``
with ``source`` (``file`` or ``paste``), the file in ``file`` or the text in
``content``, ``format`` (empty: detect), ``mode`` (``replace``, ``append``),
``offset`` (a time added to every passage: seconds, ``m:ss`` or ``h:mm:ss``)
and the confirmations ``force_links`` and ``force_redactions`` (checkboxes:
present when ticked). The body is read with the bound of the REST upload
(``api.v1.transcript_upload.read_body``: refused with 413 as soon as it
passes it, 408 when too slow) after the access checks, and the chosen
transcript may be at most ``MEETING_TRANSCRIPT_MAX_SIZE_MB``.
"""

from __future__ import annotations

import re
from collections.abc import AsyncGenerator

import pydantic
from fastapi import Request
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from specivo.api.v1.transcript_upload import file_limit, read_body, too_large
from specivo.conversations.api import TranscriptUpload
from specivo.conversations.schemas.transcript import TranscriptOptions
from specivo.core.constants import TRANSCRIPT_MAX_TIME_MS, TRANSCRIPT_UPLOAD_OVERHEAD_BYTES
from specivo.core.exceptions import AppError, ValidationError
from specivo.core.i18n import gettext as _

_FIELDS = ("csrf_token", "source", "content", "format", "mode", "offset", "force_links", "force_redactions")
_TICKED = ("1", "true", "on")
_UNIT = re.compile(r"\d{1,7}")
_SECONDS = re.compile(r"\d{1,10}(?:\.\d{1,3})?")


def _bad_offset() -> ValidationError:
    return ValidationError(_("Enter the offset as seconds, m:ss or h:mm:ss."), field="offset")


def _offset_parts(value: str) -> tuple[list[int], float]:
    """The hours and minutes (as given) and the seconds of an offset; ValidationError for another shape."""
    *head, last = value.split(":")
    if len(head) > 2 or not all(_UNIT.fullmatch(part) for part in head) or not _SECONDS.fullmatch(last):
        raise _bad_offset()
    units, seconds = [int(part) for part in head], float(last)
    # Below the largest unit, minutes and seconds stay under 60.
    if any(n >= 60 for n in [*units[1:], seconds if units else 0]):
        raise _bad_offset()
    return units, seconds


def parse_offset(text: str) -> int:
    """*text* (``90``, ``1:30``, ``1:02:03``, ``12.5``) in milliseconds; "" is 0. ValidationError otherwise."""
    value = text.strip().replace(",", ".")
    if not value:
        return 0
    units, seconds = _offset_parts(value)
    minutes = 0
    for unit in units:
        minutes = minutes * 60 + unit
    total = minutes * 60_000 + round(seconds * 1000)
    if total > TRANSCRIPT_MAX_TIME_MS:
        raise ValidationError(_("The offset is too large."), field="offset")
    return total


async def _once(body: bytes) -> AsyncGenerator[bytes]:
    yield body


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _options(fields: dict[str, str], offset_ms: int) -> TranscriptOptions:
    values: dict[str, object] = {"mode": fields.get("mode") or "replace", "offset_ms": offset_ms}
    if fields.get("format"):
        values["format"] = fields["format"]
    values["force_links"] = fields.get("force_links") in _TICKED
    values["force_redactions"] = fields.get("force_redactions") in _TICKED
    try:
        return TranscriptOptions.model_validate(values)
    except pydantic.ValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or None
        raise ValidationError(_("Choose a format and a mode from the lists."), field=field) from exc


async def _chosen(upload: object, content: str, source: str) -> tuple[bytes, str | None]:
    """The transcript the form names: the file, or the pasted text."""
    limit = file_limit()
    if source == "paste":
        data = content.replace("\r\n", "\n").encode("utf-8")
        if not data.strip():
            raise ValidationError(_("Paste the transcript text first."), field="content")
        if len(data) > limit:
            raise too_large()
        return data, None
    if not isinstance(upload, UploadFile) or not upload.filename:
        raise ValidationError(_("Choose a transcript file first."), field="file")
    data = await upload.read(limit + 1)
    if len(data) > limit:
        raise too_large()
    return data, upload.filename


async def read_import_form(request: Request) -> TranscriptUpload:
    """The transcript and options the dialog posted; 413 over the limit, 422 for a missing or bad field."""
    media = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if media != "multipart/form-data":
        raise AppError(
            code="unsupported_media_type", message=_("Send the form as multipart/form-data."), status_code=415
        )
    # Room for a file and pasted text both: the one not chosen is ignored.
    body = await read_body(request, 2 * file_limit() + TRANSCRIPT_UPLOAD_OVERHEAD_BYTES)
    # Pasted text is a form field: its bound is the transcript limit, not Starlette's 1 MiB.
    parser = MultiPartParser(
        request.headers, _once(body), max_files=1, max_fields=len(_FIELDS) + 8, max_part_size=2 * file_limit()
    )
    try:
        form = await parser.parse()
    except MultiPartException as exc:
        raise ValidationError(_("The upload is not a valid form."), field="file") from exc
    try:
        fields = {name: _text(form.get(name)) for name in _FIELDS}
        options = _options(fields, parse_offset(fields["offset"]))
        content, filename = await _chosen(form.get("file"), fields["content"], fields["source"])
    finally:
        await form.close()
    return TranscriptUpload(
        content=content,
        filename=filename,
        format=options.format,
        mode=options.mode,
        offset_ms=options.offset_ms,
        force_links=options.force_links,
        force_redactions=options.force_redactions,
    )


#: The form of a speech transcript waiting for an import: the mode and the two confirmations only.
_CHOICE_FIELDS = ("mode", "force_links", "force_redactions")
CHOICE_BODY_BYTES = 4 * 1024


async def read_import_choice(request: Request) -> tuple[str, bool, bool]:
    """The mode and confirmations of the speech import dialog: a few KB at most, no file (413, 422 otherwise)."""
    body = await read_body(request, CHOICE_BODY_BYTES)
    parser = MultiPartParser(request.headers, _once(body), max_files=0, max_fields=len(_CHOICE_FIELDS) + 2)
    try:
        form = await parser.parse()
    except MultiPartException as exc:
        raise ValidationError(_("The form is not valid."), field="mode") from exc
    try:
        values = {name: _text(form.get(name)) for name in _CHOICE_FIELDS}
    finally:
        await form.close()
    mode = "append" if values["mode"] == "append" else "replace"
    return mode, values["force_links"] == "1", values["force_redactions"] == "1"
