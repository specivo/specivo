"""Chat export files, read without a database: pure functions over bytes.

:func:`scan` reads a whole file and says what is in it (the preview, and the
check before an import); :func:`messages` gives its messages one by one, so
an import holds a few of them at a time; :func:`parse` gives both, for small
files. One format so far: ``telegram_json``
(:mod:`~specivo.conversations.exports.telegram`).

A file is other people's words and anybody can have changed it. Its limits
are checked before Python objects are made of it
(:mod:`~specivo.conversations.exports.json_stream`), and what is wrong is
reported by a code and a place in the file, never with a value from it.
"""

from __future__ import annotations

from collections.abc import Iterator

from specivo.conversations.exports import telegram
from specivo.conversations.exports.result import (
    ERROR_MESSAGES,
    MAX_FILE_BYTES,
    MAX_MESSAGES,
    ErrorCode,
    ExportAttachment,
    ExportError,
    ExportMessage,
    ExportPerson,
    ExportReport,
    ExportResult,
    FatalExportError,
    SkipCode,
)

TELEGRAM_JSON = "telegram_json"
FORMATS: tuple[str, ...] = (TELEGRAM_JSON,)


def scan(content: bytes, fmt: str = TELEGRAM_JSON, *, sample: int = 0) -> ExportReport:
    """What is in the file, with its first *sample* messages; never raises for what the file holds."""
    _check_format(fmt)
    return telegram.scan(content, sample=sample)


def messages(content: bytes, fmt: str = TELEGRAM_JSON) -> Iterator[ExportMessage]:
    """The messages that can be stored, in the order of the file; :class:`FatalExportError` where it is broken."""
    _check_format(fmt)
    return telegram.messages(content)


def parse(content: bytes, fmt: str = TELEGRAM_JSON) -> ExportResult:
    """The report with every message; none when the file has an error."""
    report = scan(content, fmt)
    return ExportResult(report=report, messages=[] if report.error else list(messages(content, fmt)))


def _check_format(fmt: str) -> None:
    if fmt not in FORMATS:
        raise ValueError(f"unknown export format {fmt!r}")


__all__ = [
    "ERROR_MESSAGES",
    "FORMATS",
    "MAX_FILE_BYTES",
    "MAX_MESSAGES",
    "TELEGRAM_JSON",
    "ErrorCode",
    "ExportAttachment",
    "ExportError",
    "ExportMessage",
    "ExportPerson",
    "ExportReport",
    "ExportResult",
    "FatalExportError",
    "SkipCode",
    "messages",
    "parse",
    "scan",
]
