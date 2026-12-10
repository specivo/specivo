"""SubRip (``.srt``).

* Blocks of an optional index line, a timing line (``00:00:01,000 -->
  00:00:02,500``, a dot works too, trailing ``X1:`` coordinates are ignored)
  and the text.
* Speaker: a ``Name:`` or ``[Name]`` prefix under the file-wide rule in
  :mod:`.speakers`, else none.
* ``<i>``, ``<b>``, ``<u>``, ``<font>`` and ``{\\an8}``-style overrides are
  stripped (one ``markup_stripped`` summary warning), entities decoded.
"""

from __future__ import annotations

from specivo.conversations.transcripts.cues import iter_blocks, read_cue
from specivo.conversations.transcripts.result import IssueCode, RawCue, Report, ensure_room
from specivo.conversations.transcripts.speakers import apply_prefix_speakers
from specivo.conversations.transcripts.text import SRT_TAGS, strip_tags, unescape


def parse_srt(text: str, report: Report) -> list[RawCue]:
    cues: list[RawCue] = []
    stripped_at: int | None = None
    stripped = 0
    for block in iter_blocks(text.split("\n")):
        ensure_room(len(cues) + 1, block.line)
        parts = read_cue(block, report)
        body, removed = strip_tags("\n".join(parts.text_lines), SRT_TAGS)
        if removed and stripped_at is None:
            stripped_at = parts.text_line
        stripped += removed
        cues.append(RawCue(parts.text_line, unescape(body), None, parts.start_ms, parts.end_ms))
    if stripped:
        report.warn(IssueCode.MARKUP_STRIPPED, stripped_at, f"{stripped} formatting tags were removed from cue text.")
    apply_prefix_speakers(cues, brackets=True)
    return cues
