"""Cue blocks shared by WebVTT and SubRip.

A block is a run of non-blank lines. In a cue block the timing line
(``start --> end [settings]``) is the first or the second line (after an
identifier or a SubRip index); the rest is the cue text.

* A timing line that cannot be read (a garbled time, a missing arrow, end
  before start) gives ``bad_timestamp`` on that line, and the cue is kept
  without times. A valid start with a missing or unreadable end keeps the start.
* A block with no timing line at all is kept without times, with
  ``bad_timestamp`` on its first line.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

from specivo.conversations.transcripts.result import IssueCode, Report
from specivo.conversations.transcripts.timecode import parse_timecode

_ARROW = re.compile(r"-{1,3}>|→")
# A line that was meant as timing: a time-like token followed by a dash or another time.
# Bounded and without overlapping repeats, so a hostile line cannot make it backtrack.
_TIMING_LIKE = re.compile(r"[ \t]*-?[0-9:.,]{5,40}(?:[ \t]*[-–—]|[ \t]+[0-9:.,]{5,40})", re.ASCII)


@dataclass(frozen=True, slots=True)
class Block:
    line: int
    lines: list[str]


@dataclass(frozen=True, slots=True)
class CueParts:
    start_ms: int | None
    end_ms: int | None
    text_lines: list[str]
    text_line: int


def iter_blocks(lines: list[str]) -> Iterator[Block]:
    """Yield the runs of non-blank lines with their 1-based first line number."""
    current: list[str] = []
    first = 0
    for number, line in enumerate(lines, start=1):
        if line.strip():
            if not current:
                first = number
            current.append(line)
        elif current:
            yield Block(first, current)
            current = []
    if current:
        yield Block(first, current)


def _timing_index(lines: list[str]) -> int | None:
    head = lines[:2]
    for index, line in enumerate(head):
        if _ARROW.search(line):
            return index
    for index, line in enumerate(head):
        if _TIMING_LIKE.match(line):
            return index
    return None


def read_cue(block: Block, report: Report) -> CueParts:
    """Split a cue block into times and text, reporting unreadable timing."""
    index = _timing_index(block.lines)
    if index is None:
        report.warn(IssueCode.BAD_TIMESTAMP, block.line, "The cue has no timing line; it is kept without times.")
        return CueParts(None, None, block.lines, block.line)
    timing_line = block.line + index
    start, end = _read_timing(block.lines[index], timing_line, report)
    return CueParts(start, end, block.lines[index + 1 :], timing_line + 1)


def _read_timing(line: str, number: int, report: Report) -> tuple[int | None, int | None]:
    left, arrow, right = _partition_arrow(line)
    start = parse_timecode(left) if arrow else None
    if start is None:
        report.warn(
            IssueCode.BAD_TIMESTAMP,
            number,
            f"Unreadable timing line {line.strip()[:80]!r}; the cue is kept without times.",
        )
        return None, None
    fields = right.split()
    end = parse_timecode(fields[0]) if fields else None
    if end is None:
        report.warn(IssueCode.BAD_TIMESTAMP, number, "The end time is missing or unreadable; only the start is kept.")
    elif end < start:
        report.warn(IssueCode.BAD_TIMESTAMP, number, "The end is before the start; the cue is kept without times.")
        return None, None
    return start, end


def _partition_arrow(line: str) -> tuple[str, str, str]:
    match = _ARROW.search(line)
    if match is None:
        return line, "", ""
    return line[: match.start()], match.group(0), line[match.end() :]
