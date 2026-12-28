"""Finding an erased person's words where they were copied to, and taking them out.

A copy is rarely the message letter by letter: it was escaped for Markdown,
put into quote lines, cut at a length, joined with its neighbours, or pasted
by hand. Both sides are therefore compared *flat* (:class:`_Flat`): without
escapes and quote marks, one space between words, one case. Every flat
character knows where it came from, so exactly the copy is replaced and
everything around it stays. No regular expression is made from what was said:
the person wrote it, and one could be made to run forever.

How much has to agree depends on what is known of the text:

- anywhere: at least :data:`LOOSE_MIN` characters in a row. Shorter ones
  ("Thank you") are anybody's words;
- a whole quote line: :data:`QUOTED_MIN`, since somebody is quoted there;
- a quote line of an item that is recorded to quote just these passages
  (*quoted*): any length, also a piece of a passage (an excerpt starts and
  ends inside one, and a long one is cut) and several of them in one line;
- a title: the beginning of what was said, as titles are made.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import cached_property

from specivo.conversations import api as conversations

QUOTED_MIN = 8
LOOSE_MIN = 20

_ERASED = conversations.ERASED_PLACEHOLDER
_ESCAPABLE = frozenset("\\`*_{}[]()#!|<>~=+.-")
_QUOTE = re.compile(r"\s{0,3}>")
#: Joins nothing visible: put into copies so that a reference in them makes no link.
_JOINER = "\u2060"
#: What stands where a text was cut.
_CUT = " .\u2026"

type Spans = list[tuple[int, int]]


class _Flat:
    """A text as it was said, and where each character of that is in the text."""

    __slots__ = ("at", "plain")

    def __init__(self, text: str, offset: int = 0) -> None:
        chars: list[str] = []
        self.at: Spans = []
        i, gap = 0, False
        while i < len(text):
            start, char = i, text[i]
            if char == "\\" and text[i + 1 : i + 2] in _ESCAPABLE and i + 1 < len(text):
                i += 1
                char = text[i]
            i += 1
            if char.isspace() or char in (">", _JOINER):
                gap = gap or char != _JOINER
                continue
            if gap and chars:
                chars.append(" ")
                self.at.append((offset + start, offset + start))
            gap = False
            for folded in char.casefold():
                chars.append(folded)
                self.at.append((offset + start, offset + i))
        self.plain = "".join(chars)

    def span(self, start: int, end: int) -> tuple[int, int]:
        """Where characters *start* to *end* (not empty) are in the text."""
        return self.at[start][0], self.at[end - 1][1]

    def spans_of(self, words: str) -> Spans:
        found, start = [], self.plain.find(words)
        while start >= 0:
            found.append(self.span(start, start + len(words)))
            start = self.plain.find(words, start + len(words))
        return found


def _overlap(head: str, tail: str) -> int:
    """How many characters at the end of *head* are the beginning of *tail* (in linear time)."""
    joined = f"{tail[: len(head)]}\0{head[-len(tail) :] if tail else ''}"
    longest = [0] * len(joined)
    for i in range(1, len(joined)):
        k = longest[i - 1]
        while k and joined[i] != joined[k]:
            k = longest[k - 1]
        longest[i] = k + (joined[i] == joined[k])
    return longest[-1]


def _without(text: str, spans: Spans) -> str:
    """*text* with one placeholder for each run of *spans*, which may overlap."""
    out, end = [], 0
    runs: list[list[int]] = []
    for start, stop in sorted(spans):
        if runs and not text[runs[-1][1] : start].strip():
            runs[-1][1] = max(runs[-1][1], stop)
        else:
            runs.append([start, stop])
    for start, stop in runs:
        out += [text[end:start], _ERASED]
        end = stop
    return "".join([*out, text[end:]])


class ErasedWords:
    """What the person said, ready to be looked for."""

    def __init__(self, words: Iterable[str]) -> None:
        self._said = list(dict.fromkeys(words))

    @cached_property
    def _texts(self) -> set[str]:
        """What was said, whole messages and passages."""
        return {plain for word in self._said if (plain := _Flat(word).plain)}

    @cached_property
    def _pieces(self) -> list[str]:
        """The texts and each of their lines, the longest first."""
        lines = {_Flat(line).plain for word in self._said for line in word.splitlines()}
        return sorted((self._texts | lines) - {""}, key=lambda piece: (-len(piece), piece))

    def clean(self, text: str | None, *, quoted: bool = False) -> str | None:
        """*text* with ``[erased]`` in place of every copy, the same text when it has none; see the module."""
        if not text or not self._texts:
            return text
        flat = _Flat(text)
        spans = [span for piece in self._pieces if len(piece) >= LOOSE_MIN for span in flat.spans_of(piece)]
        start = 0
        for line in text.split("\n"):
            if _QUOTE.match(line):
                spans += self._in_line(_Flat(line, start), quoted)
            start += len(line) + 1
        return _without(text, spans) if spans else text

    def clean_title(self, title: str) -> str:
        """A title: also one made of the beginning of what was said."""
        flat = _Flat(title)
        spans = [span for piece in self._pieces if len(piece) >= LOOSE_MIN for span in flat.spans_of(piece)]
        start = flat.plain.rstrip(_CUT)
        if len(start) >= QUOTED_MIN:
            if any(text.startswith(start) for text in self._texts):
                return _ERASED
            if spans:
                spans += self._cut_off(flat)
        return _without(title, spans) if spans else title

    def _in_line(self, flat: _Flat, quoted: bool) -> Spans:
        """The copies in one quote line."""
        plain = flat.plain.strip(_CUT)
        if not plain:
            return []
        whole = [flat.span(0, len(flat.plain))]
        if (quoted or len(plain) >= QUOTED_MIN) and any(flat.plain == piece for piece in self._pieces):
            return whole
        if not quoted or len(plain) < QUOTED_MIN:
            return []
        if any(plain in text for text in self._texts):
            return whole
        spans = [span for piece in self._pieces if len(piece) >= QUOTED_MIN for span in flat.spans_of(piece)]
        return spans + self._cut_off(flat)

    def _cut_off(self, flat: _Flat) -> Spans:
        """The first and the last passage of a joined quote, which can begin and end inside what was said."""
        spans: Spans = []
        begins = max((_overlap(text, flat.plain) for text in self._texts), default=0)
        if begins >= QUOTED_MIN:
            spans.append(flat.span(0, begins))
        uncut = flat.plain.rstrip(_CUT)
        ends = max((_overlap(uncut, text) for text in self._texts), default=0)
        if ends >= QUOTED_MIN:
            spans.append(flat.span(len(uncut) - ends, len(uncut)))
        return spans
