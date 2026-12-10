"""WebVTT: Microsoft Teams, Zoom cloud recordings and generic captions.

* Speaker: the first voice span (``<v Alex Kim>`` as Teams writes it), else a
  ``Name:`` prefix under the file-wide rule in :mod:`.speakers` (Zoom), else none.
* Skipped: the ``WEBVTT`` header block, ``NOTE``, ``STYLE`` and ``REGION`` blocks.
* Cue settings after the end time (``align:start position:10%``) are ignored.
* Cue tags are stripped (one ``markup_stripped`` summary warning), entities
  decoded. A missing ``WEBVTT`` header is tolerated.
"""

from __future__ import annotations

from collections.abc import Iterator

from specivo.conversations.transcripts.cues import Block, iter_blocks, read_cue
from specivo.conversations.transcripts.result import IssueCode, RawCue, Report, ensure_room
from specivo.conversations.transcripts.speakers import apply_prefix_speakers
from specivo.conversations.transcripts.text import VTT_TAGS, strip_tags, take_voice, unescape

_SKIPPED_BLOCKS = ("NOTE", "STYLE", "REGION")


def _is_skipped(first_line: str, is_first_block: bool) -> bool:
    word = first_line.strip().split(maxsplit=1)[0] if first_line.strip() else ""
    if is_first_block and word.startswith("WEBVTT"):
        return True
    return word in _SKIPPED_BLOCKS and "-->" not in first_line


def _cue_blocks(text: str) -> Iterator[Block]:
    """The blocks that may be cues. A cue glued to the header (no blank line) is kept."""
    for number, block in enumerate(iter_blocks(text.split("\n"))):
        if not _is_skipped(block.lines[0], number == 0):
            yield block
        elif number == 0:
            arrows = [index for index, line in enumerate(block.lines) if index and "-->" in line]
            if arrows:
                yield Block(block.line + arrows[0], block.lines[arrows[0] :])


def parse_vtt(text: str, report: Report) -> list[RawCue]:
    cues: list[RawCue] = []
    stripped_at: int | None = None
    stripped = 0
    for block in _cue_blocks(text):
        ensure_room(len(cues) + 1, block.line)
        parts = read_cue(block, report)
        speaker, body = take_voice("\n".join(parts.text_lines))
        body, removed = strip_tags(body, VTT_TAGS)
        if removed and stripped_at is None:
            stripped_at = parts.text_line
        stripped += removed
        cues.append(RawCue(parts.text_line, unescape(body), speaker, parts.start_ms, parts.end_ms))
    if stripped:
        report.warn(IssueCode.MARKUP_STRIPPED, stripped_at, f"{stripped} formatting tags were removed from cue text.")
    apply_prefix_speakers(cues)
    return cues
