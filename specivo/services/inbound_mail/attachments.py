"""Choose attachment candidates using the upload service's file policy."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from email.message import Message
from pathlib import PurePosixPath
from tempfile import SpooledTemporaryFile

from specivo.core.constants import MAX_FILES_PER_COMMENT
from specivo.services.attachment_policy import attachment_upload_refusal
from specivo.services.attachment_service import attachment_size_limit
from specivo.services.inbound_mail.mime_parts import disposition as part_disposition
from specivo.services.inbound_mail.mime_parts import filename as part_filename
from specivo.services.inbound_mail.mime_parts import iter_parts

_FILENAME_LIMIT = 255
_FALLBACK_FILENAME = "attachment"
_FILENAME_CONTROLS = {"Cc", "Cf", "Cs"}
_BASE64_WHITESPACE = re.compile(r"[ \t\r\n]+")
_BASE64 = re.compile(r"[A-Za-z0-9+/]*={0,2}")
_QP_ESCAPE = re.compile(r"=(?:[0-9A-Fa-f]{2}|(?P<soft>\r?\n)|=)")
_SPOOL_LIMIT = 1024 * 1024
_EXCLUDED_TYPES = {
    "application/pgp-signature": "signature",
    "application/pkcs7-signature": "signature",
    "application/x-pkcs7-signature": "signature",
    "text/calendar": "calendar",
    "message/rfc822": "embedded_message",
    "message/global": "embedded_message",
    "application/ms-tnef": "tnef",
    "application/vnd.ms-tnef": "tnef",
}


@dataclass(frozen=True)
class MailAttachment:
    filename: str
    content_type: str
    _part: Message = field(repr=False)

    def open(self) -> SpooledTemporaryFile[bytes]:
        """Decode on demand. The caller owns the returned, rewound file."""
        payload = self._part.get_payload(decode=True)
        file = SpooledTemporaryFile[bytes](max_size=_SPOOL_LIMIT, mode="w+b")
        try:
            if isinstance(payload, bytes):
                file.write(payload)
            file.seek(0)
        except BaseException:
            file.close()
            raise
        return file


@dataclass(frozen=True)
class SkippedAttachment:
    filename: str
    content_type: str
    reason: str


def safe_filename(raw: str | None, *, limit: int = _FILENAME_LIMIT) -> str:
    """Give an incoming filename a bounded, single-component display name of at most *limit* characters."""
    basename = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    clean = "".join(char for char in basename if unicodedata.category(char) not in _FILENAME_CONTROLS)
    name = unicodedata.normalize("NFC", clean.strip())
    if not name or name in {".", ".."}:
        return _FALLBACK_FILENAME
    if len(name) <= limit:
        return name
    suffix = PurePosixPath(name).suffix[: limit - 1]
    return name[: limit - len(suffix)] + suffix


def _structural_refusal(part: Message, filename: str, disposition: str | None) -> str | None:
    content_type = part.get_content_type()
    if content_type in _EXCLUDED_TYPES:
        return _EXCLUDED_TYPES[content_type]
    if filename.casefold() == "winmail.dat":
        return "tnef"
    if content_type.startswith("image/") and (
        disposition == "inline" or (disposition != "attachment" and part.get("Content-ID") is not None)
    ):
        return "inline"
    if part.is_multipart():
        return "multipart"
    return None


def _estimated_size(part: Message, limit: int) -> int:
    # get_payload(decode=False) may still run the sender's charset codec on an
    # 8-bit body. The parser stores the wire bytes as ASCII with surrogate escapes.
    payload = vars(part).get("_payload")
    if not isinstance(payload, str):
        return 0
    size = len(payload)
    if size <= limit:
        return size
    encoding = str(part.get("Content-Transfer-Encoding", "")).strip().lower()
    if encoding == "base64":
        compact = _BASE64_WHITESPACE.sub("", payload)
        sextets = len(compact.rstrip("="))
        if _BASE64.fullmatch(compact) is not None and sextets % 4 != 1:
            return sextets * 3 // 4
        # Invalid encodings can be returned verbatim by the mail library.
        return size
    if encoding == "quoted-printable":
        return size - sum(len(match[0]) - (0 if match["soft"] else 1) for match in _QP_ESCAPE.finditer(payload))
    return size


def select_attachments(
    mail: Message, *, max_file_size: int | None = None
) -> tuple[list[MailAttachment], list[SkippedAttachment]]:
    """Select up to one comment's worth of files without decoding any transfer encoding.

    Apply the upload service's type and size prechecks before counting file slots.
    The upload service still validates the decoded file.
    """
    limit = attachment_size_limit() if max_file_size is None else max_file_size
    kept: list[MailAttachment] = []
    skipped: list[SkippedAttachment] = []
    for part in iter_parts(mail):
        raw_filename = part_filename(part)
        filename = safe_filename(raw_filename)
        disposition = part_disposition(part)
        content_type = part.get_content_type()
        reason = _structural_refusal(part, filename, disposition)
        if reason is None:
            if disposition != "attachment" and raw_filename is None:
                continue
            reason = attachment_upload_refusal(content_type, _estimated_size(part, limit), limit)
            if reason is None and len(kept) >= MAX_FILES_PER_COMMENT:
                reason = "file_limit"
        if reason is None:
            kept.append(MailAttachment(filename, content_type, part))
        else:
            skipped.append(SkippedAttachment(filename, content_type, reason))
    return kept, skipped
