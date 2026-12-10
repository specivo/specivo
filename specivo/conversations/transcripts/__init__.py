"""Pure transcript parsers: a file made by another tool to passages and a report.

Specivo does no speech-to-text; transcripts come in as files. This package
never imports ``specivo.models`` or the database, does no I/O and is safe on
hostile input: it either returns passages with warnings, or no passages and
fatal errors, never raising for bad input.

Formats (see :mod:`.detect`): ``vtt`` (:mod:`.vtt`), ``srt`` (:mod:`.srt`),
``whisperx_json`` (:mod:`.whisperx`), ``plain`` (:mod:`.plain`) and the
canonical ``specivo_json`` (:mod:`.canonical`). Shared steps: :mod:`.decode`
(size, encoding), :mod:`.finalize` (clean-up, order checks, limits).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from specivo.conversations.transcripts.canonical import parse_canonical, to_canonical_json
from specivo.conversations.transcripts.decode import decode
from specivo.conversations.transcripts.detect import FORMATS, JSON_FAMILY, detect, json_format
from specivo.conversations.transcripts.finalize import finalize
from specivo.conversations.transcripts.jsonfields import load_json
from specivo.conversations.transcripts.plain import parse_plain
from specivo.conversations.transcripts.result import (
    FATAL_CODES,
    FatalParseError,
    IssueCode,
    ParsedPassage,
    ParseIssue,
    ParseResult,
    RawCue,
    Report,
    SpeakerCount,
    fatal,
)
from specivo.conversations.transcripts.srt import parse_srt
from specivo.conversations.transcripts.vtt import parse_vtt
from specivo.conversations.transcripts.whisperx import parse_whisperx

__all__ = [
    "FATAL_CODES",
    "FORMATS",
    "IssueCode",
    "ParseIssue",
    "ParseResult",
    "ParsedPassage",
    "SpeakerCount",
    "parse",
    "to_canonical_json",
]

_TEXT_PARSERS: dict[str, Callable[[str, Report], list[RawCue]]] = {
    "vtt": parse_vtt,
    "srt": parse_srt,
    "plain": parse_plain,
}
_JSON_PARSERS: dict[str, Callable[[Any, Report], list[RawCue]]] = {
    "whisperx_json": parse_whisperx,
    "specivo_json": parse_canonical,
}


def _resolve_format(text: str, filename: str | None, format: str | None) -> str:
    if format is not None:
        if format not in FORMATS:
            raise fatal(IssueCode.UNKNOWN_FORMAT, f"Unknown format {format[:40]!r}; use one of {', '.join(FORMATS)}.")
        return format
    detected = detect(text, filename)
    if detected is None:
        raise fatal(
            IssueCode.UNKNOWN_FORMAT,
            f"Cannot tell the format of {(filename or 'the file')[:80]!r}; choose one of {', '.join(FORMATS)}.",
        )
    return detected


def _raw_cues(text: str, chosen: str, report: Report) -> tuple[str, list[RawCue]]:
    if chosen in _TEXT_PARSERS:
        return chosen, _TEXT_PARSERS[chosen](text, report)
    data = load_json(text)
    if chosen == JSON_FAMILY:
        chosen = json_format(data)
    return chosen, _JSON_PARSERS[chosen](data, report)


def parse(content: bytes, filename: str | None = None, format: str | None = None) -> ParseResult:
    """Parse a transcript file.

    ``format`` (one of :data:`FORMATS`) overrides detection from ``filename``
    and the content. A result with errors has no passages.
    """
    report = Report()
    chosen: str | None = format if format in FORMATS else None
    try:
        text = decode(content)
        chosen = _resolve_format(text, filename, format)
        chosen, cues = _raw_cues(text, chosen, report)
        passages, speakers = finalize(cues, report)
    except FatalParseError as exc:
        return ParseResult(
            format=chosen if chosen in FORMATS else None,
            warnings=tuple(report.warnings),
            errors=tuple(exc.issues),
            warning_counts=dict(report.counts),
        )
    return ParseResult(
        format=chosen,
        passages=tuple(passages),
        speakers=speakers,
        warnings=tuple(report.warnings),
        warning_counts=dict(report.counts),
    )
