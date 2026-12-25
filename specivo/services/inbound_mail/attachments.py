"""Choose attachment candidates; the upload service owns the file policy."""

from __future__ import annotations

from dataclasses import dataclass, field
from email.message import Message
from tempfile import SpooledTemporaryFile

from specivo.core.constants import MAX_FILES_PER_COMMENT
from specivo.services.inbound_mail.mime_parts import iter_parts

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
    filename: str | None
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
    filename: str | None
    content_type: str
    reason: str


def _skip_reason(part: Message, filename: str | None, disposition: str | None) -> str | None:
    content_type = part.get_content_type()
    if content_type in _EXCLUDED_TYPES:
        return _EXCLUDED_TYPES[content_type]
    if filename and filename.casefold() == "winmail.dat":
        return "tnef"
    if disposition == "inline" or (
        disposition != "attachment" and content_type.startswith("image/") and part.get("Content-ID") is not None
    ):
        return "inline"
    if part.is_multipart():
        return "multipart"
    return None


def select_attachments(mail: Message) -> tuple[list[MailAttachment], list[SkippedAttachment]]:
    """Select up to one comment's worth of files without decoding any transfer encoding."""
    kept: list[MailAttachment] = []
    skipped: list[SkippedAttachment] = []
    for part in iter_parts(mail):
        filename = part.get_filename()
        disposition = part.get_content_disposition()
        content_type = part.get_content_type()
        reason = _skip_reason(part, filename, disposition)
        if reason is None and (disposition == "attachment" or filename):
            if len(kept) < MAX_FILES_PER_COMMENT:
                kept.append(MailAttachment(filename, content_type, part))
            else:
                reason = "file_limit"
        if reason is not None:
            skipped.append(SkippedAttachment(filename, content_type, reason))
    return kept, skipped
