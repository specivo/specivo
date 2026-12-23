"""Result types shared by the transcript parsers.

A parser turns the input into :class:`RawCue` objects; :mod:`.finalize` cleans
them up and builds the public :class:`ParseResult`. Problems are collected in a
:class:`Report`: warnings keep the passage (or skip just that cue), fatal
errors abort the parse through :class:`FatalParseError` and nothing is
imported.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from specivo.core.constants import TRANSCRIPT_INFO_CODES, TRANSCRIPT_MAX_PASSAGES, TRANSCRIPT_MAX_REPORTED_ISSUES


class IssueCode(StrEnum):
    """Every code a parse report can carry."""

    # Fatal: nothing is imported.
    NOT_TEXT = "not_text"
    UNKNOWN_FORMAT = "unknown_format"
    INVALID_JSON = "invalid_json"
    INVALID_STRUCTURE = "invalid_structure"
    NO_PASSAGES = "no_passages"
    TOO_LARGE = "too_large"
    TOO_MANY_PASSAGES = "too_many_passages"
    BAD_ENCODING = "bad_encoding"
    UNSUPPORTED_VERSION = "unsupported_version"
    # Warnings: the transcript is imported.
    BAD_TIMESTAMP = "bad_timestamp"
    OUT_OF_ORDER = "out_of_order"
    OVERLAP = "overlap"
    EMPTY_CUE = "empty_cue"
    NO_SPEAKER = "no_speaker"
    LONG_PASSAGE_SPLIT = "long_passage_split"
    MARKUP_STRIPPED = "markup_stripped"
    DUPLICATE_CUE = "duplicate_cue"
    SPEAKER_TRUNCATED = "speaker_truncated"
    # A Specivo Speech segment names a speaker id its "speakers" list lacks.
    UNLISTED_SPEAKER = "unlisted_speaker"
    # Reported by the tool that made the transcript (Specivo Speech): a warning
    # of the service or a partial transcript.
    SPEECH_WARNING = "speech_warning"
    # Information, not a problem: a model a stage of Specivo Speech ran.
    SPEECH_MODEL = "speech_model"


FATAL_CODES = frozenset(
    {
        IssueCode.NOT_TEXT,
        IssueCode.UNKNOWN_FORMAT,
        IssueCode.INVALID_JSON,
        IssueCode.INVALID_STRUCTURE,
        IssueCode.NO_PASSAGES,
        IssueCode.TOO_LARGE,
        IssueCode.TOO_MANY_PASSAGES,
        IssueCode.BAD_ENCODING,
        IssueCode.UNSUPPORTED_VERSION,
    }
)

# Report entries that inform without warning: listed with the warnings, not counted as ones.
INFO_CODES = TRANSCRIPT_INFO_CODES


@dataclass(frozen=True, slots=True)
class ParseIssue:
    """One problem in the input.

    ``line`` is the 1-based line of the input; it is ``None`` for a problem of
    the whole file (size, encoding, a summary) and inside JSON, where ``path``
    (for example ``$.segments[3].start``) says where instead.
    """

    line: int | None
    code: str
    message: str
    path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"line": self.line, "code": self.code, "message": self.message, "path": self.path}


@dataclass(frozen=True, slots=True)
class ParsedPassage:
    """One passage, shaped like a row of the passage model.

    ``position`` is the 1-based order in the file; ``line`` is the input line
    the passage starts on (``None`` for JSON input). Text is plain text.
    """

    position: int
    speaker: str | None
    start_ms: int | None
    end_ms: int | None
    text: str
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "speaker": self.speaker,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "text": self.text,
            "line": self.line,
        }


@dataclass(frozen=True, slots=True)
class SpeakerCount:
    """A speaker label as given in the file and how many passages carry it."""

    label: str
    count: int


@dataclass(frozen=True, slots=True)
class ParseResult:
    """What a parse produced. Any error means no passages are returned."""

    format: str | None
    passages: tuple[ParsedPassage, ...] = ()
    speakers: tuple[SpeakerCount, ...] = ()
    warnings: tuple[ParseIssue, ...] = ()
    errors: tuple[ParseIssue, ...] = ()
    # Counts per warning code, including warnings beyond the reported ones.
    warning_counts: dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "passages": [p.to_dict() for p in self.passages],
            "speakers": [{"label": s.label, "count": s.count} for s in self.speakers],
            "warnings": [w.to_dict() for w in self.warnings],
            "errors": [e.to_dict() for e in self.errors],
            "warning_counts": dict(self.warning_counts),
        }


@dataclass(slots=True)
class RawCue:
    """A passage as a parser found it, before clean-up and checks."""

    line: int | None
    text: str
    speaker: str | None = None
    start_ms: int | None = None
    end_ms: int | None = None
    path: str | None = None


class FatalParseError(Exception):
    """Aborts a parse; the issues become the result's errors."""

    def __init__(self, issues: list[ParseIssue]) -> None:
        super().__init__(issues[0].message if issues else "transcript parse failed")
        self.issues = issues


def fatal(code: IssueCode, message: str, line: int | None = None, path: str | None = None) -> FatalParseError:
    """Build the exception for a single fatal error (``raise fatal(...)``)."""
    return FatalParseError([ParseIssue(line, code.value, message, path)])


class Report:
    """Collects warnings and deferred errors, keeping a bounded list and full counts."""

    def __init__(self) -> None:
        self.warnings: list[ParseIssue] = []
        self.errors: list[ParseIssue] = []
        self.counts: Counter[str] = Counter()

    def warn(self, code: IssueCode, line: int | None, message: str, path: str | None = None) -> None:
        self.counts[code.value] += 1
        if len(self.warnings) < TRANSCRIPT_MAX_REPORTED_ISSUES:
            self.warnings.append(ParseIssue(line, code.value, message, path))

    def error(self, code: IssueCode, line: int | None, message: str, path: str | None = None) -> None:
        """Record a fatal error but keep going, to report more than the first one."""
        if len(self.errors) < TRANSCRIPT_MAX_REPORTED_ISSUES:
            self.errors.append(ParseIssue(line, code.value, message, path))

    def raise_errors(self) -> None:
        if self.errors:
            raise FatalParseError(list(self.errors))


# Raw cues a parser may collect before giving up: room for skipped empty and
# duplicate cues, while a file of millions of tiny cues stops early.
RAW_CUE_LIMIT = 2 * TRANSCRIPT_MAX_PASSAGES


def ensure_room(count: int, line: int | None = None) -> None:
    """Raise ``too_many_passages`` once a parser holds more than :data:`RAW_CUE_LIMIT` cues."""
    if count > RAW_CUE_LIMIT:
        raise fatal(
            IssueCode.TOO_MANY_PASSAGES,
            f"The file has more than {RAW_CUE_LIMIT} cues; the limit is {TRANSCRIPT_MAX_PASSAGES} passages.",
            line=line,
        )
