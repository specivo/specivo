"""Pure transcript parsers: a file made by another tool to passages and a report.

Specivo does no speech-to-text; transcripts come in as files. This package
never imports ``specivo.models`` or the database, does no I/O and is safe on
hostile input: it either returns passages with warnings, or no passages and
fatal errors, never raising for bad input.

Formats (see :mod:`.detect`): ``vtt`` (:mod:`.vtt`), ``srt`` (:mod:`.srt`),
``whisperx_json`` (:mod:`.whisperx`), ``plain`` (:mod:`.plain`), the
canonical ``specivo_json`` (:mod:`.canonical`) and ``speech-transcript`` of
Specivo Speech (:mod:`.speech`; :func:`parse_speech_transcript` takes the
document already loaded, as a speech job holds it). Shared steps: :mod:`.decode`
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
    INFO_CODES,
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
from specivo.conversations.transcripts.speech import FORMAT_NAME as SPEECH_FORMAT
from specivo.conversations.transcripts.speech import parse_speech
from specivo.conversations.transcripts.srt import parse_srt
from specivo.conversations.transcripts.vtt import parse_vtt
from specivo.conversations.transcripts.whisperx import parse_whisperx

__all__ = [
    "FATAL_CODES",
    "FORMATS",
    "INFO_CODES",
    "IssueCode",
    "ParseIssue",
    "ParseResult",
    "ParsedPassage",
    "SpeakerCount",
    "parse",
    "parse_speech_transcript",
    "to_canonical_json",
]

# Text formats read the decoded text, JSON formats the loaded document.
_PARSERS: dict[str, Callable[[Any, Report], list[RawCue]]] = {
    "vtt": parse_vtt,
    "srt": parse_srt,
    "plain": parse_plain,
    "whisperx_json": parse_whisperx,
    "specivo_json": parse_canonical,
    SPEECH_FORMAT: parse_speech,
}
_TEXT_FORMATS = frozenset({"vtt", "srt", "plain"})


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


def _source(text: str, chosen: str) -> tuple[str, Any]:
    """The format and what its parser reads: the text, or the loaded JSON (whose shape picks the format)."""
    if chosen in _TEXT_FORMATS:
        return chosen, text
    data = load_json(text)
    return (json_format(data) if chosen == JSON_FAMILY else chosen), data


def _finished(chosen: str, cues: list[RawCue], report: Report) -> ParseResult:
    passages, speakers = finalize(cues, report)
    return ParseResult(
        format=chosen,
        passages=tuple(passages),
        speakers=speakers,
        warnings=tuple(report.warnings),
        warning_counts=dict(report.counts),
    )


def _failed(chosen: str | None, report: Report, exc: FatalParseError) -> ParseResult:
    return ParseResult(
        format=chosen if chosen in FORMATS else None,
        warnings=tuple(report.warnings),
        errors=tuple(exc.issues),
        warning_counts=dict(report.counts),
    )


def parse(content: bytes, filename: str | None = None, format: str | None = None) -> ParseResult:
    """Parse a transcript file.

    ``format`` (one of :data:`FORMATS`) overrides detection from ``filename``
    and the content. A result with errors has no passages.
    """
    report = Report()
    chosen: str | None = format if format in FORMATS else None
    try:
        text = decode(content)
        chosen, source = _source(text, _resolve_format(text, filename, format))
        return _finished(chosen, _PARSERS[chosen](source, report), report)
    except FatalParseError as exc:
        return _failed(chosen, report, exc)


def parse_speech_transcript(data: Any) -> ParseResult:
    """Parse a ``speech-transcript`` document that is already loaded (a Specivo Speech result).

    The same result as :func:`parse` of the file, without decoding or loading
    it again. The caller bounds the document's size first, as :func:`parse`
    does with ``TRANSCRIPT_MAX_BYTES``; the passage limits apply here too.
    """
    report = Report()
    try:
        return _finished(SPEECH_FORMAT, parse_speech(data, report), report)
    except FatalParseError as exc:
        return _failed(SPEECH_FORMAT, report, exc)
