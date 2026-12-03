"""The canonical ``specivo_json`` shape, read and written.

``{"format": "specivo_json", "version": 1, "passages": [{"speaker": "Alex Kim",
"start_ms": 5000, "end_ms": 8500, "text": "We ship on Friday."}]}``.
``format`` and ``version`` are optional on input; when present they must be
``"specivo_json"`` and ``1``. ``speaker``, ``start_ms`` and ``end_ms`` may be
null or absent; times are integer milliseconds. :func:`to_canonical_json`
writes the same shape, so a parsed transcript round-trips.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from specivo.conversations.transcripts.jsonfields import list_field, optional_text, required_text
from specivo.conversations.transcripts.result import IssueCode, ParsedPassage, RawCue, Report, ensure_room
from specivo.conversations.transcripts.timecode import checked_ms

FORMAT_NAME = "specivo_json"
VERSION = 1


def _millis(item: dict[str, Any], key: str, path: str, report: Report) -> int | None:
    value = item.get(key)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        report.error(IssueCode.INVALID_STRUCTURE, None, f'"{key}" must be an integer or null.', f"{path}.{key}")
        return None
    millis = checked_ms(value)
    if millis is None:
        report.warn(
            IssueCode.BAD_TIMESTAMP, None, f'"{key}" is out of range; the passage has no {key}.', f"{path}.{key}"
        )
    return millis


def _check_header(data: dict[str, Any], report: Report) -> None:
    if data.get("format", FORMAT_NAME) != FORMAT_NAME:
        report.error(IssueCode.INVALID_STRUCTURE, None, f'"format" must be "{FORMAT_NAME}".', "$.format")
    version = data.get("version", VERSION)
    if type(version) is not int or version != VERSION:
        report.error(IssueCode.INVALID_STRUCTURE, None, f'"version" must be {VERSION}.', "$.version")


def parse_canonical(data: Any, report: Report) -> list[RawCue]:
    items = list_field(data, "passages", report)
    if isinstance(data, dict):
        _check_header(data, report)
    ensure_room(len(items))
    cues: list[RawCue] = []
    for index, item in enumerate(items):
        path = f"$.passages[{index}]"
        if not isinstance(item, dict):
            report.error(IssueCode.INVALID_STRUCTURE, None, "A passage must be an object.", path)
            continue
        text = required_text(item, "text", path, report)
        speaker = optional_text(item, "speaker", path, report)
        start = _millis(item, "start_ms", path, report)
        end = _millis(item, "end_ms", path, report)
        cues.append(RawCue(None, text, speaker, start, end, path))
    report.raise_errors()
    return cues


def to_canonical_json(passages: Iterable[ParsedPassage]) -> str:
    """Serialise passages to the canonical shape (UTF-8 text, not ASCII-escaped)."""
    document = {
        "format": FORMAT_NAME,
        "version": VERSION,
        "passages": [
            {"speaker": p.speaker, "start_ms": p.start_ms, "end_ms": p.end_ms, "text": p.text} for p in passages
        ],
    }
    return json.dumps(document, ensure_ascii=False, indent=2)
