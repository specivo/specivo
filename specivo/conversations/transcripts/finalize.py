"""Clean-up and checks every format shares, from raw cues to passages.

In file order, for each cue:

1. Text and speaker are normalised (control characters dropped, whitespace
   collapsed). An empty text is ``empty_cue`` and skipped. A speaker label over
   :data:`TRANSCRIPT_MAX_SPEAKER_CHARS` is cut to that length
   (``speaker_truncated``).
2. An end before the start is ``bad_timestamp``; the passage keeps no times.
3. A cue equal to the one before (speaker, times and text) is
   ``duplicate_cue`` and skipped.
4. A start before the previous timed passage's start is ``out_of_order``;
   otherwise a start before its end is ``overlap``. Both are kept in file order.
5. Text over :data:`TRANSCRIPT_MAX_PASSAGE_CHARS` is split at sentence ends
   (``long_passage_split``); the pieces share the time span in proportion to
   their length.

Then: more than :data:`TRANSCRIPT_MAX_PASSAGES` passages is
``too_many_passages``, none is ``no_passages``, and passages without a speaker
give one ``no_speaker`` summary warning.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from specivo.conversations.transcripts.result import (
    IssueCode,
    ParsedPassage,
    RawCue,
    Report,
    SpeakerCount,
    fatal,
)
from specivo.conversations.transcripts.text import normalize, split_long
from specivo.core.constants import (
    TRANSCRIPT_MAX_PASSAGE_CHARS,
    TRANSCRIPT_MAX_PASSAGES,
    TRANSCRIPT_MAX_SPEAKER_CHARS,
)

_Key = tuple[str | None, int | None, int | None, str]


@dataclass(slots=True)
class _Order:
    """The last timed passage, for the order and overlap checks."""

    start_ms: int | None = None
    end_ms: int | None = None

    def check(self, cue: RawCue, report: Report) -> None:
        start = cue.start_ms
        if start is None:
            return
        if self.start_ms is not None and start < self.start_ms:
            report.warn(
                IssueCode.OUT_OF_ORDER,
                cue.line,
                "This passage starts before the one above; kept in file order.",
                cue.path,
            )
        elif self.end_ms is not None and start < self.end_ms:
            report.warn(
                IssueCode.OVERLAP, cue.line, "This passage starts before the one above ends; both are kept.", cue.path
            )
        self.start_ms = start
        self.end_ms = cue.end_ms


def _speaker(cue: RawCue, report: Report) -> str | None:
    if cue.speaker is None:
        return None
    label = normalize(cue.speaker)
    if len(label) > TRANSCRIPT_MAX_SPEAKER_CHARS:
        report.warn(
            IssueCode.SPEAKER_TRUNCATED,
            cue.line,
            f"The speaker label is longer than {TRANSCRIPT_MAX_SPEAKER_CHARS} characters; it was cut.",
            cue.path,
        )
        label = label[:TRANSCRIPT_MAX_SPEAKER_CHARS].rstrip()
    return label or None


def _times(cue: RawCue, report: Report) -> tuple[int | None, int | None]:
    start, end = cue.start_ms, cue.end_ms
    if start is not None and end is not None and end < start:
        report.warn(
            IssueCode.BAD_TIMESTAMP,
            cue.line,
            "The end is before the start; the passage is kept without times.",
            cue.path,
        )
        return None, None
    return start, end


def _pieces(cue: RawCue, report: Report) -> list[tuple[str, int | None, int | None]]:
    if len(cue.text) <= TRANSCRIPT_MAX_PASSAGE_CHARS:
        return [(cue.text, cue.start_ms, cue.end_ms)]
    texts = split_long(cue.text, TRANSCRIPT_MAX_PASSAGE_CHARS)
    report.warn(
        IssueCode.LONG_PASSAGE_SPLIT,
        cue.line,
        f"A passage of {len(cue.text)} characters was split into {len(texts)}.",
        cue.path,
    )
    start, end = cue.start_ms, cue.end_ms
    if start is None or end is None:
        return [(text, start if i == 0 else None, None) for i, text in enumerate(texts)]
    total = sum(len(text) for text in texts)
    pieces: list[tuple[str, int | None, int | None]] = []
    done = 0
    for text in texts:
        piece_start = start + (end - start) * done // total
        done += len(text)
        pieces.append((text, piece_start, start + (end - start) * done // total))
    return pieces


def _summary(passages: list[ParsedPassage], report: Report) -> tuple[SpeakerCount, ...]:
    if not passages:
        raise fatal(IssueCode.NO_PASSAGES, "The file holds no passages.")
    counts = Counter(p.speaker for p in passages if p.speaker is not None)
    missing = [p for p in passages if p.speaker is None]
    if missing:
        report.warn(
            IssueCode.NO_SPEAKER,
            missing[0].line,
            f"{len(missing)} of {len(passages)} passages have no speaker.",
        )
    return tuple(SpeakerCount(label, count) for label, count in counts.items())


def finalize(cues: Iterable[RawCue], report: Report) -> tuple[list[ParsedPassage], tuple[SpeakerCount, ...]]:
    """Turn raw cues into numbered passages and the speaker summary."""
    passages: list[ParsedPassage] = []
    order = _Order()
    previous: _Key | None = None
    for cue in cues:
        cue.text = normalize(cue.text)
        if not cue.text:
            report.warn(IssueCode.EMPTY_CUE, cue.line, "The cue has no text; it is skipped.", cue.path)
            continue
        cue.speaker = _speaker(cue, report)
        cue.start_ms, cue.end_ms = _times(cue, report)
        key = (cue.speaker, cue.start_ms, cue.end_ms, cue.text)
        if key == previous:
            report.warn(IssueCode.DUPLICATE_CUE, cue.line, "The cue repeats the one above; it is skipped.", cue.path)
            continue
        previous = key
        order.check(cue, report)
        for text, start, end in _pieces(cue, report):
            if len(passages) >= TRANSCRIPT_MAX_PASSAGES:
                raise fatal(
                    IssueCode.TOO_MANY_PASSAGES,
                    f"The file has more than {TRANSCRIPT_MAX_PASSAGES} passages.",
                    line=cue.line,
                    path=cue.path,
                )
            passages.append(ParsedPassage(len(passages) + 1, cue.speaker, start, end, text, cue.line))
    return passages, _summary(passages, report)
