"""Where a passage link's words are, and where a merge puts them; pure, no database.

A link's words run from a **start** in its first passage to an **end** in
its last (the same passage for a link to one passage), in code points:

- one passage: ``span_start`` / ``span_end`` both set (a span of it) or both
  NULL (all of it);
- a range: ``span_start`` is where the words begin in the first passage
  (NULL: at its start, never 0) and ``span_end`` where they stop in the last
  (NULL: at its end). Each end is set or NULL on its own, so a range that
  never had offsets quotes whole passages, as before offsets existed.

The database refuses a range start of 0; it cannot know a passage's length,
so every write path (create, split, merge, edit, redact) stores a range end
at its last passage's own end as none itself, and a merge stores a span
covering all of the merged passage as none (``MergeLayout.part``).

:class:`Extent` is that shape as the columns hold it. :func:`merged_extent`
moves one link through a merge of two passages (``first`` and ``second``)
so it keeps quoting exactly the words it quoted; :func:`union` covers two
links the merge folds into one. The hooks
(``specivo.services.passage_link_hooks``) load the links, call these and
write the result.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace

Span = tuple[int, int]


@dataclass(frozen=True)
class MergeLayout:
    """Where each passage's words are in the merged text (``join_texts``), in code points.

    ``first`` and ``second`` are None when that passage's words are the whole
    merged text (or it has none): a link to it then stays span-less. The merge
    trims the first passage's text after ``first_end`` and the second's first
    ``lead`` code points (whitespace); the second's offsets move by ``shift``.
    """

    shift: int
    length: int
    first: Span | None
    second: Span | None
    first_end: int
    lead: int

    @classmethod
    def of(cls, first_text: str, second_text: str, shift: int) -> MergeLayout:
        length = shift + len(second_text)
        lead = len(second_text) - len(second_text.lstrip())
        first_end = len(first_text.rstrip())
        first, second = cls.part((0, first_end), length), cls.part((shift + lead, length), length)
        return cls(shift, length, first, second, first_end, lead)

    @staticmethod
    def part(span: Span, length: int) -> Span | None:
        """*span*, or None when it is empty or all of a text of *length*."""
        start, end = span
        return None if end <= start or (start, end) == (0, length) else span

    def start_at(self, on_second: bool, offset: int | None) -> int:
        """Where words that began at *offset* (None: the passage's start) begin in the merged text.

        A start in the first passage's trimmed whitespace begins at the second's words.
        """
        if on_second:
            return self.shift + max(offset or 0, self.lead)
        if offset is not None and offset >= self.first_end:
            return self.shift + self.lead
        return offset or 0

    def end_at(self, on_second: bool, offset: int | None) -> int:
        """Where words that stopped at *offset* (None: the passage's end) stop in the merged text.

        An end in the second passage's trimmed whitespace stops at the end of the first's words.
        """
        if not on_second:
            return self.first_end if offset is None else min(offset, self.first_end)
        if offset is None:
            return self.length
        return self.shift + offset if offset > self.lead else self.first_end


@dataclass(frozen=True)
class Extent:
    """A link's words as its columns hold them (see the module docstring); ``dropped``: an offset was given up."""

    passage_id: uuid.UUID
    start: int | None
    end_passage_id: uuid.UUID | None
    end: int | None
    dropped: bool = False


@dataclass(frozen=True)
class Merge:
    """A merge: *second* goes into *first*, laid out as *layout*."""

    first: uuid.UUID
    second: uuid.UUID
    layout: MergeLayout

    def on_merged(self, passage_id: uuid.UUID | None) -> bool:
        return passage_id in (self.first, self.second)


def merged_extent(extent: Extent, merge: Merge, *, follows_text: bool) -> Extent:
    """*extent* after *merge*: the same words, now in the merged passage where they were in either.

    *follows_text*: a link of the issue-key rule, made again from the text; to
    one passage it stays span-less (all of the merged one) rather than taking
    its passage's words.
    """
    if extent.end_passage_id is None:
        return _merged_single(extent, merge, follows_text=follows_text)
    lay = merge.layout
    start, end = extent.start, extent.end
    passage_id, end_passage_id = extent.passage_id, extent.end_passage_id
    if merge.on_merged(passage_id):
        start = lay.start_at(passage_id == merge.second, start)
        passage_id = merge.first
    if merge.on_merged(end_passage_id):
        end = lay.end_at(end_passage_id == merge.second, end)
        end_passage_id = merge.first
    if passage_id == end_passage_id:  # a range of the two merged passages: their words, in the one
        return _on_merged(start or 0, lay.length if end is None else end, merge, dropped=extent.dropped)
    return _range(passage_id, start, end_passage_id, end, merge, dropped=extent.dropped)


def _merged_single(extent: Extent, merge: Merge, *, follows_text: bool) -> Extent:
    lay, on_second = merge.layout, extent.passage_id == merge.second
    if extent.start is None or extent.end is None:
        if follows_text:
            return replace(extent, passage_id=merge.first)
        return _on_merged(lay.start_at(on_second, None), lay.end_at(on_second, None), merge, dropped=extent.dropped)
    start, end = lay.start_at(on_second, extent.start), lay.end_at(on_second, extent.end)
    if start >= end:  # only the whitespace the merge trims: the words of its passage, and it says when
        words = lay.second if on_second else lay.first
        start, end = words if words is not None else (0, lay.length)
        return _on_merged(start, end, merge, dropped=True)
    return _on_merged(start, end, merge, dropped=extent.dropped)


def _on_merged(start: int, end: int, merge: Merge, *, dropped: bool) -> Extent:
    """Words of the merged passage from *start* to *end*; span-less when they are all of it."""
    span = MergeLayout.part((start, end), merge.layout.length)
    if span is None:
        return Extent(merge.first, None, None, None, dropped=dropped or end <= start)
    return Extent(merge.first, span[0], None, span[1], dropped=dropped)


def _range(
    passage_id: uuid.UUID,
    start: int | None,
    end_passage_id: uuid.UUID,
    end: int | None,
    merge: Merge,
    *,
    dropped: bool,
) -> Extent:
    """A range, its offsets stored as the columns hold them: no start offset 0, no end offset at the merged end."""
    if passage_id == merge.first and start == 0:
        start = None
    if end_passage_id == merge.first and end is not None:
        if end <= 0:  # the first passage had no words: the end gives way to the whole merged passage
            return Extent(passage_id, start, end_passage_id, None, dropped=True)
        if end >= merge.layout.length:
            end = None
    return Extent(passage_id, start, end_passage_id, end, dropped=dropped)


def union(kept: Extent, other: Extent, merge: Merge, further_end: uuid.UUID | None) -> Extent:
    """The smallest extent covering two links folded on the merged passage (both start there).

    *further_end* is the later of their two last passages when they differ and
    neither is the merged one (the caller reads the reading order).
    """
    start, dropped = min(kept.start or 0, other.start or 0), any(e.dropped for e in (kept, other))
    ends = [(e.end_passage_id or merge.first, e.end) for e in (kept, other)]
    beyond = [(pid, end) for pid, end in ends if pid != merge.first]
    if not beyond:
        end = max(merge.layout.length if e is None else e for _pid, e in ends)
        return _on_merged(start, end, merge, dropped=dropped)
    last, end_offset = _later_end(beyond, further_end)
    return _range(merge.first, start, last, end_offset, merge, dropped=dropped)


def _later_end(ends: list[tuple[uuid.UUID, int | None]], further_end: uuid.UUID | None) -> tuple[uuid.UUID, int | None]:
    """Of range ends past the merged passage, the later: on *further_end* when they differ, the later offset there."""
    # Two different last passages: the later one (the first found when the reading order is unknown).
    last = ends[0][0] if len({pid for pid, _e in ends}) == 1 else (further_end or ends[0][0])
    offsets = [end for pid, end in ends if pid == last]
    return last, (None if None in offsets else max(e for e in offsets if e is not None))
