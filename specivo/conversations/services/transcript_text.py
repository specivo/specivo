"""Pure text and time arithmetic of transcript review: where a passage may be split, how parts and times divide.

No database and no ORM: :mod:`specivo.conversations.services.transcript_review` calls these.

Split points
------------
``at`` counts **Unicode code points** of the passage text (a Python string
index), not UTF-16 units or bytes. A browser's ``selectionStart`` counts
UTF-16 units; a client converts it (``Array.from(text.slice(0, i)).length``).

A split must never cut a user-perceived character in two. :func:`safe_split_point`
moves a point that falls inside one to the start of that character, or to its
end when the start is the start of the text:

- a base letter and the marks that combine with it (Thai vowel and tone marks
  above and below a consonant, ``SARA AM``; any non-spacing, spacing or
  enclosing mark);
- an emoji and its modifiers, variation selectors and tag characters, two
  characters joined by a zero-width joiner, and the two regional indicators
  of a flag;
- ``CR LF``;
- a surrogate pair. A stored text never holds surrogates (PostgreSQL's UTF-8
  cannot), so this only guards strings built in code.

A point at 0 or at the end, or one whose parts would be empty once the
whitespace at the cut is trimmed, is refused (:class:`BadSplitPointError`).

Redaction spans
---------------
A redacted span (:func:`redaction_span`) counts code points the same way and
is widened, never narrowed, to whole user-perceived characters: its start
moves back and its end forward to the nearest boundary, so no mark or joined
half of a hidden character is left visible next to the placeholder.

Spans after a text edit
-----------------------
A span of the old text (a passage link's) is carried into the new text by
:func:`remap_spans`, or given up:

- The two texts are aligned by a diff: the common start and end first, then
  :class:`difflib.SequenceMatcher` over the changed middle (skipped when the
  middle is too long to compare cheaply, :data:`MAX_DIFF_CELLS`). A span
  whose code points all lie in one unchanged stretch moves with it.
- Failing that, the exact quoted text is looked for near where the span's
  start lands (as far after the last unchanged stretch before it as it was
  in the old text): the nearest occurrence no further away than the quote's
  own length is taken.
- A kept span always holds exactly the old quoted text and starts and ends
  on whole user-perceived characters of the new text (a tone mark typed onto
  its last Thai letter changes the words, so the span is given up).
- An edge that falls inside one of the *whole* strings given (the redaction
  placeholder) is moved out to cover that string whole, as a redaction does.

None means the words changed: the caller drops the span (the link then
covers the whole passage).
"""

from __future__ import annotations

import difflib
import unicodedata
from collections.abc import Sequence

#: Code points that always attach to the character before them, beyond the mark categories.
_EXTENDERS = frozenset(
    {
        0x200C,  # zero-width non-joiner
        0x200D,  # zero-width joiner
        0x0E33,  # THAI CHARACTER SARA AM (a spacing mark in grapheme clustering)
        0x0EB3,  # LAO VOWEL SIGN AM
    }
)
_MARK_CATEGORIES = frozenset({"Mn", "Mc", "Me"})
_ZWJ = "‍"


class BadSplitPointError(ValueError):
    """The split point leaves an empty part or lies outside the text."""


class BadSpanError(ValueError):
    """A redaction span that is empty or lies outside the text."""


#: Ranges of code points that attach to the character before them.
_EXTENDER_RANGES: tuple[tuple[int, int], ...] = (
    (0xFE00, 0xFE0F),  # variation selectors
    (0xE0100, 0xE01EF),  # variation selectors supplement
    (0x1F3FB, 0x1F3FF),  # emoji skin tone modifiers
    (0xE0020, 0xE007F),  # tag characters
)


def _extends(char: str) -> bool:
    """Whether *char* always belongs to the character before it."""
    code = ord(char)
    if code in _EXTENDERS or unicodedata.category(char) in _MARK_CATEGORIES:
        return True
    return any(low <= code <= high for low, high in _EXTENDER_RANGES)


def _pairs(previous: str, char: str) -> bool:
    """Whether *previous* and *char* form one unit: after a joiner, ``CR LF``, a surrogate pair."""
    if previous in (_ZWJ, "\r"):
        return previous == _ZWJ or char == "\n"
    return 0xD800 <= ord(previous) <= 0xDBFF and 0xDC00 <= ord(char) <= 0xDFFF


def _attaches(previous: str, char: str) -> bool:
    """Whether *char* belongs to the same user-perceived character as *previous* (no split between them)."""
    return _extends(char) or _pairs(previous, char)


def _regional(char: str) -> bool:
    return 0x1F1E6 <= ord(char) <= 0x1F1FF


def _inside_flag(text: str, at: int) -> bool:
    """Whether *at* falls between the two regional indicators of one flag (an odd run of them before it)."""
    if not (_regional(text[at - 1]) and _regional(text[at])):
        return False
    run = 0
    while at - 1 - run >= 0 and _regional(text[at - 1 - run]):
        run += 1
    return run % 2 == 1


def _is_boundary(text: str, at: int) -> bool:
    if at <= 0 or at >= len(text):
        return True
    return not (_attaches(text[at - 1], text[at]) or _inside_flag(text, at))


def safe_split_point(text: str, at: int) -> int:
    """*at* moved to the nearest boundary of a user-perceived character; see the module docstring.

    Moves back to the start of the character *at* falls in; when that is the
    start of the text, forward to its end instead. Raises :class:`BadSplitPointError`
    for a point outside ``1 .. len(text) - 1``.
    """
    if at <= 0 or at >= len(text):
        raise BadSplitPointError(at)
    back = at
    while back > 0 and not _is_boundary(text, back):
        back -= 1
    if back > 0:
        return back
    forward = at
    while forward < len(text) and not _is_boundary(text, forward):
        forward += 1
    if forward >= len(text):
        raise BadSplitPointError(at)
    return forward


def redaction_span(text: str, start: int, end: int) -> tuple[int, int]:
    """*start* and *end* widened to whole user-perceived characters; see the module docstring.

    Raises :class:`BadSpanError` unless ``0 <= start < end <= len(text)``.
    """
    if start < 0 or end > len(text) or start >= end:
        raise BadSpanError(start, end)
    while start > 0 and not _is_boundary(text, start):
        start -= 1
    while end < len(text) and not _is_boundary(text, end):
        end += 1
    return start, end


#: Above this many ``old x new`` code points of changed middle, :func:`remap_spans` does not run the diff.
MAX_DIFF_CELLS = 1_000_000

#: An unchanged stretch of two texts: ``(start in the old, start in the new, length)``.
_Block = tuple[int, int, int]


def _common_ends(old: str, new: str) -> tuple[int, int]:
    """The lengths of the common start and the common end of *old* and *new* (not overlapping)."""
    limit = min(len(old), len(new))
    head = 0
    while head < limit and old[head] == new[head]:
        head += 1
    tail = 0
    while tail < limit - head and old[-1 - tail] == new[-1 - tail]:
        tail += 1
    return head, tail


def _unchanged(old: str, new: str) -> list[_Block]:
    """The stretches *old* and *new* share, in order: the common start, the diff of the middle, the common end."""
    head, tail = _common_ends(old, new)
    blocks: list[_Block] = [(0, 0, head)]
    middle_old, middle_new = old[head : len(old) - tail], new[head : len(new) - tail]
    if middle_old and middle_new and len(middle_old) * len(middle_new) <= MAX_DIFF_CELLS:
        matcher = difflib.SequenceMatcher(None, middle_old, middle_new, autojunk=False)
        blocks += [(head + i, head + j, n) for i, j, n in matcher.get_matching_blocks()]
    blocks.append((len(old) - tail, len(new) - tail, tail))
    return [block for block in blocks if block[2] > 0]


def _carried(blocks: Sequence[_Block], start: int, end: int) -> tuple[int, int] | None:
    """``start..end`` moved with the one unchanged stretch that holds all of it; None when none does."""
    for i, j, n in blocks:
        if i <= start and end <= i + n:
            return j + start - i, j + end - i
    return None


def _projected(blocks: Sequence[_Block], at: int) -> int:
    """Where code point *at* of the old text lands in the new: as far after the last stretch before it as it was."""
    landed = at
    for i, j, _n in blocks:
        if i > at:
            break
        landed = j + at - i
    return landed


def _nearby(new: str, quoted: str, around: int) -> tuple[int, int] | None:
    """The occurrence of *quoted* in *new* on whole characters nearest *around*, within the quote's length."""
    reach = len(quoted)
    found: list[int] = []
    at = new.find(quoted, max(0, around - reach))
    while at != -1 and at <= around + reach:
        if _is_boundary(new, at) and _is_boundary(new, at + len(quoted)):
            found.append(at)
        at = new.find(quoted, at + 1)
    if not found:
        return None
    best = min(found, key=lambda candidate: abs(candidate - around))
    return best, best + len(quoted)


def _cover_whole(text: str, start: int, end: int, whole: Sequence[str]) -> tuple[int, int]:
    """*start* and *end* moved out of any occurrence of the *whole* strings they fall inside."""
    for token in whole:
        if not token:
            continue
        at = text.find(token)
        while at != -1:
            if at < start < at + len(token):
                start = at
            if at < end < at + len(token):
                end = at + len(token)
            at = text.find(token, at + 1)
    return start, end


def remap_spans(
    old: str, new: str, spans: Sequence[tuple[int, int]], whole: Sequence[str] = ()
) -> list[tuple[int, int] | None]:
    """Each span ``(start, end)`` of *old* in *new*, or None when its words changed; see the module docstring.

    The texts are compared once for all the spans.
    """
    blocks = _unchanged(old, new)
    return [_remapped(old, new, blocks, start, end, whole) for start, end in spans]


def _remapped(
    old: str, new: str, blocks: Sequence[_Block], start: int, end: int, whole: Sequence[str]
) -> tuple[int, int] | None:
    start, end = max(start, 0), min(end, len(old))
    if start >= end:
        return None
    moved = _carried(blocks, start, end)
    if moved is None or not (_is_boundary(new, moved[0]) and _is_boundary(new, moved[1])):
        moved = _nearby(new, old[start:end], _projected(blocks, start))
    if moved is None:
        return None
    return _cover_whole(new, *moved, whole)


def split_text(text: str, at: int) -> tuple[str, str]:
    """The two parts of *text* split at code point *at* (made safe), the whitespace at the cut trimmed.

    Raises :class:`BadSplitPointError` when either part would be empty.
    """
    point = safe_split_point(text, at)
    first, second = text[:point].rstrip(), text[point:].lstrip()
    if not first or not second:
        raise BadSplitPointError(at)
    return first, second


def split_time(start_ms: int | None, end_ms: int | None, at: int, length: int) -> int | None:
    """The time where the second part starts, in proportion to *at* within a text of *length* code points.

    None when the passage lacks a start or an end time.
    """
    if start_ms is None or end_ms is None or length <= 0:
        return None
    return start_ms + round((end_ms - start_ms) * at / length)


def split_times(
    start_ms: int | None, end_ms: int | None, point_ms: int | None
) -> tuple[tuple[int | None, int | None], tuple[int | None, int | None]]:
    """The ``(start, end)`` of the two parts: they meet at *point_ms*; without one each keeps its own end only."""
    if point_ms is None:
        return (start_ms, None), (None, end_ms)
    return (start_ms, point_ms), (point_ms, end_ms)


def point_in_range(start_ms: int | None, end_ms: int | None, point_ms: int) -> bool:
    """Whether a given split time lies within the passage's times (a missing bound does not limit it)."""
    if start_ms is not None and point_ms < start_ms:
        return False
    return end_ms is None or point_ms <= end_ms


def join_texts(first: str, second: str) -> str:
    """Two passage texts merged: joined with one space, the whitespace at the join trimmed."""
    left, right = first.rstrip(), second.lstrip()
    if not left or not right:
        return left + right
    return f"{left} {right}"


def merged_times(
    first: tuple[int | None, int | None], second: tuple[int | None, int | None]
) -> tuple[int | None, int | None]:
    """The start of the first and the end of the second, each falling back to the other passage's own.

    The end is never before the start (``ck_passages_times``), even for passages stored out of time order.
    """
    start = first[0] if first[0] is not None else second[0]
    end = second[1] if second[1] is not None else first[1]
    if start is not None and end is not None and end < start:
        end = start
    return start, end
