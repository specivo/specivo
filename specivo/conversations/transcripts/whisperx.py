"""WhisperX and plain Whisper JSON.

``{"segments": [{"start": 1.5, "end": 3.0, "text": "...", "speaker": "SPEAKER_00"}]}``.
Times are seconds (integers or floats), rounded to milliseconds. ``speaker`` is
optional (plain Whisper has none); ``words``, ``word_segments`` and any other
key are ignored.

Structure problems are fatal ``invalid_structure`` with the JSON path: the
top level is not an object, ``segments`` is missing or not a list, a segment is
not an object, ``text`` is missing or not a string, ``speaker`` is not a
string, a time is not a number (``"1.5"`` as a string included). A time that
is a number but missing, negative or too large is ``bad_timestamp``.
"""

from __future__ import annotations

from typing import Any

from specivo.conversations.transcripts.jsonfields import is_number, list_field, optional_text, required_text
from specivo.conversations.transcripts.result import IssueCode, RawCue, Report, ensure_room
from specivo.conversations.transcripts.timecode import seconds_to_ms


def _seconds(segment: dict[str, Any], key: str, path: str, report: Report) -> int | None:
    value = segment.get(key)
    if value is None:
        report.warn(
            IssueCode.BAD_TIMESTAMP, None, f'"{key}" is missing; the passage has no {key} time.', f"{path}.{key}"
        )
        return None
    if not is_number(value):
        report.error(IssueCode.INVALID_STRUCTURE, None, f'"{key}" must be a number of seconds.', f"{path}.{key}")
        return None
    millis = seconds_to_ms(value)
    if millis is None:
        report.warn(
            IssueCode.BAD_TIMESTAMP, None, f'"{key}" is out of range; the passage has no {key} time.', f"{path}.{key}"
        )
    return millis


def parse_whisperx(data: Any, report: Report) -> list[RawCue]:
    segments = list_field(data, "segments", report)
    ensure_room(len(segments))
    cues: list[RawCue] = []
    for index, segment in enumerate(segments):
        path = f"$.segments[{index}]"
        if not isinstance(segment, dict):
            report.error(IssueCode.INVALID_STRUCTURE, None, "A segment must be an object.", path)
            continue
        text = required_text(segment, "text", path, report)
        speaker = optional_text(segment, "speaker", path, report)
        start = _seconds(segment, "start", path, report)
        end = _seconds(segment, "end", path, report)
        cues.append(RawCue(None, text, speaker, start, end, path))
    report.raise_errors()
    return cues
