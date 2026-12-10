"""Plain text transcripts.

Lines, read one at a time (blank lines are ignored):

* ``Name: text`` starts a passage of ``Name`` (the name rule is in
  :mod:`.speakers`). An optional time may come first: ``[00:01:02] Name:``,
  ``00:01:02 Name:`` or ``(1:02) Name:``.
* A line holding only a time (Google Meet's saved transcript puts one between
  blocks) ends the passage above and gives its time to the next passage.
* ``[Name] 00:01:02`` (Zoom's saved closed captions) ends the passage above;
  the next line starts a passage of ``Name`` at that time, whatever it holds.
* Any other line continues the passage above, or starts one without a speaker.

Plain text has start times at most; ``end_ms`` stays empty. A time that cannot
be read gives ``bad_timestamp`` and the passage has no time. Text is taken
literally: nothing that looks like markup is stripped.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from specivo.conversations.transcripts.result import IssueCode, RawCue, Report, ensure_room
from specivo.conversations.transcripts.speakers import split_colon_prefix
from specivo.conversations.transcripts.timecode import parse_timecode
from specivo.core.constants import TRANSCRIPT_MAX_SPEAKER_CHARS

_TIME = r"[0-9]{1,7}(?::[0-9]{2}){1,2}(?:[.,][0-9]{1,3})?"
_TIME_ONLY = re.compile(rf"\[({_TIME})\]|\(({_TIME})\)|({_TIME})", re.ASCII)
_LEADING_TIME = re.compile(rf"(?:\[({_TIME})\]|\(({_TIME})\)|({_TIME}))\s+(.*)", re.ASCII)
_ZOOM_HEADER = re.compile(rf"\[([^\[\]]{{1,{TRANSCRIPT_MAX_SPEAKER_CHARS}}})\]\s+({_TIME})", re.ASCII)


@dataclass(slots=True)
class _Passage:
    line: int
    speaker: str | None
    start_ms: int | None
    parts: list[str] = field(default_factory=list)

    def to_cue(self) -> RawCue:
        return RawCue(self.line, " ".join(self.parts), self.speaker, self.start_ms, None)


@dataclass(slots=True)
class _State:
    report: Report
    cues: list[RawCue] = field(default_factory=list)
    current: _Passage | None = None
    pending_time: int | None = None
    zoom_speaker: tuple[str, int | None] | None = None

    def flush(self) -> None:
        if self.current is not None:
            ensure_room(len(self.cues) + 1, self.current.line)
            self.cues.append(self.current.to_cue())
            self.current = None

    def start(self, line: int, speaker: str | None, start_ms: int | None, text: str) -> None:
        self.flush()
        self.current = _Passage(line, speaker, start_ms, [text])
        self.pending_time = None

    def time(self, value: str, line: int) -> int | None:
        millis = parse_timecode(value)
        if millis is None:
            self.report.warn(
                IssueCode.BAD_TIMESTAMP, line, f"Unreadable time {value[:40]!r}; the passage is kept without a time."
            )
        return millis


def _time_group(match: re.Match[str]) -> str:
    """The time of whichever of the three notations matched (the first three groups)."""
    return next(group for group in match.groups()[:3] if group is not None)


def _read_line(state: _State, line: str, number: int) -> None:
    if state.zoom_speaker is not None:
        speaker, start_ms = state.zoom_speaker
        state.zoom_speaker = None
        state.start(number, speaker, start_ms, line)
        return
    if match := _ZOOM_HEADER.fullmatch(line):
        name = " ".join(match.group(1).split())
        if name:
            state.flush()
            state.zoom_speaker = (name, state.time(match.group(2), number))
            return
    if match := _TIME_ONLY.fullmatch(line):
        state.flush()
        state.pending_time = state.time(_time_group(match), number)
        return
    start_ms = state.pending_time
    rest = line
    if (match := _LEADING_TIME.fullmatch(line)) and split_colon_prefix(match.group(4)):
        start_ms = state.time(_time_group(match), number)
        rest = match.group(4)
    if named := split_colon_prefix(rest):
        state.start(number, named[0], start_ms, named[1])
    elif state.current is not None:
        state.current.parts.append(line)
    else:
        state.start(number, None, start_ms, line)


def parse_plain(text: str, report: Report) -> list[RawCue]:
    state = _State(report)
    for number, raw in enumerate(text.split("\n"), start=1):
        line = raw.strip()
        if line:
            _read_line(state, line, number)
    state.flush()
    if state.zoom_speaker is not None:
        report.warn(
            IssueCode.EMPTY_CUE, None, f"The last caption of {state.zoom_speaker[0]!r} has no text; it is skipped."
        )
    return state.cues
