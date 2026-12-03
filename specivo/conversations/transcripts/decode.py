"""Bytes to text: size limit, binary sniffing, encodings, line endings.

Accepted: UTF-8 with or without a byte order mark, and UTF-16 (little or big
endian) with a byte order mark. UTF-16 without a mark and UTF-32 are
``bad_encoding``; input with NUL bytes or mostly control characters is
``not_text``. CRLF and lone CR line endings become LF.
"""

from __future__ import annotations

import codecs

from specivo.conversations.transcripts.result import IssueCode, fatal
from specivo.core.constants import TRANSCRIPT_MAX_BYTES

_SNIFF_BYTES = 8192
# Share of control characters (other than whitespace) above which input is binary.
_MAX_CONTROL_SHARE = 0.05
# A few stray control characters in a short file are cleaned up, not refused.
_MIN_CONTROLS = 16
_TEXT_CONTROLS = frozenset("\t\n\r\f\v")


def decode(content: bytes) -> str:
    """Return the text of ``content`` with LF line endings, or raise a fatal error."""
    if len(content) > TRANSCRIPT_MAX_BYTES:
        raise fatal(
            IssueCode.TOO_LARGE,
            f"The file is {len(content)} bytes; the limit is {TRANSCRIPT_MAX_BYTES} bytes.",
        )
    if content.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        raise fatal(IssueCode.BAD_ENCODING, "UTF-32 is not supported; save the file as UTF-8.")
    if content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = _decode_utf16(content)
    else:
        text = _decode_utf8(content.removeprefix(codecs.BOM_UTF8))
    if _looks_binary(text):
        raise fatal(IssueCode.NOT_TEXT, "The file is not text.")
    # A second byte order mark (a file saved twice with one) is dropped too.
    return text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def _decode_utf16(content: bytes) -> str:
    try:
        # The "utf-16" codec reads the byte order mark and drops it.
        return content.decode("utf-16")
    except UnicodeDecodeError:
        raise fatal(IssueCode.BAD_ENCODING, "The file starts with a UTF-16 mark but is not valid UTF-16.") from None


def _decode_utf8(body: bytes) -> str:
    if b"\x00" in body:
        if _looks_utf16_without_bom(body):
            raise fatal(
                IssueCode.BAD_ENCODING, "The file looks like UTF-16 without a byte order mark; save it as UTF-8."
            )
        raise fatal(IssueCode.NOT_TEXT, "The file is not text.")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as exc:
        before = body[: exc.start]
        line = before.count(b"\n") + before.count(b"\r") - before.count(b"\r\n") + 1
        raise fatal(
            IssueCode.BAD_ENCODING,
            f"The file is not valid UTF-8 (byte {exc.start}); save it as UTF-8.",
            line=line,
        ) from None


def _looks_utf16_without_bom(body: bytes) -> bool:
    """True when every other byte of the start is NUL, as in ASCII text saved as UTF-16."""
    head = body[:64]
    if len(head) < 4:
        return False
    return head[1::2].count(0) == len(head[1::2]) or head[0::2].count(0) == len(head[0::2])


def _looks_binary(text: str) -> bool:
    head = text[:_SNIFF_BYTES]
    if not head:
        return False
    if "\x00" in head:
        return True
    controls = sum(1 for ch in head if ch < " " and ch not in _TEXT_CONTROLS)
    return controls > _MIN_CONTROLS and controls / len(head) > _MAX_CONTROL_SHARE
