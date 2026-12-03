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
"""

from __future__ import annotations

import unicodedata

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
