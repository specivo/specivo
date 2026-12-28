"""Finding an erased person's words where they were copied to, and taking them out.

A copy is rarely the message letter by letter: it was escaped for Markdown,
put into quote lines, cut at a length, joined with its neighbours, or pasted
by hand. Both sides are therefore compared *flat* (:class:`_Flat`): without
quote marks, one space between words, one case. What was said is plain text
and keeps its backslashes; the text it is looked for in is read twice, with
its Markdown escapes undone (a quote Specivo made) and as it stands (a paste).
Every flat character knows where it came from, so exactly the copy is replaced
and everything around it stays. No regular expression is made from what was said:
the person wrote it, and one could be made to run forever.

How much has to agree depends on what is known of the text:

- anywhere: at least :data:`LOOSE_MIN` characters in a row. Shorter ones
  ("Thank you") are anybody's words;
- a whole quote line: :data:`QUOTED_MIN`, since somebody is quoted there;
- a quote line of an item that is recorded to quote just these passages
  (*quoted*): any length when it is a whole message or line; several passages
  joined in one line; a piece of one (an excerpt starts and ends inside a
  passage) from :data:`LOOSE_MIN` between whole words, or from
  :data:`QUOTED_MIN` at the end of a line that was cut, which a line with
  nothing but an ellipsis after it says;
- a title: the beginning of what was said, as titles are made.

What is left can still hold a piece of the words. :meth:`ErasedWords.traces`
says so, for a person to look at.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from functools import cached_property

from specivo.conversations import api as conversations

QUOTED_MIN = 8
LOOSE_MIN = 20
#: So many characters in a row that agree with what was said are a trace of it; shorter texts count whole.
TRACE = 12
#: The same at the beginning or the end of what a quote line still says.
TRACE_MIN = 4

_ERASED = conversations.ERASED_PLACEHOLDER
_ESCAPABLE = frozenset("\\`*_{}[]()#!|<>~=+.-")
_QUOTE = re.compile(r"\s{0,3}>")
#: Joins nothing visible: put into copies so that a reference in them makes no link.
_JOINER = "\u2060"
#: What stands where a text was cut.
_CUT = " .\u2026"
_WORDS = re.compile(r"\w+")

type Spans = list[tuple[int, int]]


class _Flat:
    """A text as it was said, and where each character of that is in the text."""

    __slots__ = ("at", "plain")

    def __init__(self, text: str, offset: int = 0, *, markdown: bool) -> None:
        chars: list[str] = []
        self.at: Spans = []
        i, gap = 0, False
        while i < len(text):
            start, char = i, text[i]
            if markdown and char == "\\" and text[i + 1 : i + 2] in _ESCAPABLE and i + 1 < len(text):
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

    def between_words(self, start: int, end: int) -> bool:
        """Whether characters *start* to *end* neither begin nor end inside a word."""
        plain = self.plain
        return not any(0 < at < len(plain) and plain[at - 1].isalnum() and plain[at].isalnum() for at in (start, end))

    def spans_of(self, words: str) -> Spans:
        found, start = [], self.plain.find(words)
        while start >= 0:
            found.append(self.span(start, start + len(words)))
            start = self.plain.find(words, start + len(words))
        return found


def _both(text: str, offset: int = 0) -> tuple[_Flat, ...]:
    """*text* as Markdown and, where that differs, as it stands."""
    return tuple(_Flat(text, offset, markdown=markdown) for markdown in ((True, False) if "\\" in text else (True,)))


def _quote_lines(text: str) -> Iterator[tuple[tuple[_Flat, ...], bool]]:
    """Each quote line, and whether it was cut: a line with an ellipsis alone comes next, maybe after an empty one."""
    lines, start = text.split("\n"), 0
    for i, line in enumerate(lines):
        if _QUOTE.match(line):
            following = [bare for later in lines[i + 1 : i + 3] if (bare := later.strip("> \t\r"))]
            yield _both(line, start), following[:1] == ["\u2026"]
        start += len(line) + 1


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
        #: One text comes again and again: in the issue, each entry of its history and each webhook body.
        self._cleaned: dict[tuple[str, bool], str] = {}
        self._traced: dict[str, bool] = {}

    @cached_property
    def _texts(self) -> set[str]:
        """What was said, whole messages and passages."""
        return {_Flat(word, markdown=False).plain for word in self._said} - {""}

    @cached_property
    def _pieces(self) -> list[str]:
        """The texts and each of their lines, the longest first."""
        lines = {_Flat(line, markdown=False).plain for word in self._said for line in word.splitlines()}
        return sorted((self._texts | lines) - {""}, key=lambda piece: (-len(piece), piece))

    @cached_property
    def _traces(self) -> tuple[set[str], list[str]]:
        """Every run of :data:`TRACE` characters of what was said, and the texts that are shorter."""
        runs = {text[i : i + TRACE] for text in self._texts for i in range(len(text) - TRACE + 1)}
        return runs, [piece for piece in self._pieces if TRACE_MIN <= len(piece) < TRACE]

    @cached_property
    def _short(self) -> tuple[set[str], set[str]]:
        """What was said in one word too short to look for: any, and those that are numbers."""
        words = {piece.strip(_CUT) for piece in self._pieces}
        single = {word for word in words if len(word) < TRACE_MIN and _WORDS.fullmatch(word)}
        return single, {word for word in single if any(char.isdigit() for char in word)}

    def traces(self, text: str | None) -> bool:
        """Whether *text* still has something in common with what was said, more than chance would give.

        Asked of a text that was cleaned. In a quote line much less is enough:
        a few characters at an end, a short answer, or anything at all where
        the quote was cut.
        """
        if not text:
            return False
        if text not in self._traced:
            self._traced[text] = self._has_traces(text)
        return self._traced[text]

    def _has_traces(self, text: str) -> bool:
        runs, short = self._traces
        for flat in _both(text):
            plain = flat.plain
            if any(plain[i : i + TRACE] in runs for i in range(len(plain) - TRACE + 1)):
                return True
            if plain in self._pieces:  # all of it, however short: a copy, or somebody who said the same
                return True
            if any(piece in plain for piece in short) or not self._short[1].isdisjoint(_WORDS.findall(plain)):
                return True
        return any(self._in_quote(flat.plain, cut) for flats, cut in _quote_lines(text) for flat in flats)

    def _in_quote(self, line: str, cut: bool) -> bool:
        """Whether a quote line has a piece of the words beside what was replaced."""
        rest = [part.strip() for part in line.split(_ERASED)]
        if cut and _WORDS.search(rest[-1]):
            return True
        return any(self._is_piece(part) for part in rest if _WORDS.search(part))

    def _is_piece(self, part: str) -> bool:
        if not self._short[0].isdisjoint(_WORDS.findall(part)):
            return True
        if len(part) < TRACE_MIN:
            return False
        return any(
            part in text or _overlap(text, part) >= TRACE_MIN or _overlap(part, text) >= TRACE_MIN
            for text in self._texts
        )

    def clean(self, text: str | None, *, quoted: bool = False) -> str | None:
        """*text* with ``[erased]`` in place of every copy, the same text when it has none; see the module."""
        if not text or not self._texts:
            return text
        known = self._cleaned.get((text, quoted))
        if known is None:
            known = self._cleaned[text, quoted] = self._clean(text, quoted)
        return known

    def _clean(self, text: str, quoted: bool) -> str:
        spans = self._anywhere(text)
        for flats, cut in _quote_lines(text):
            spans += [span for flat in flats for span in self._in_line(flat, quoted, cut)]
        return _without(text, spans) if spans else text

    def _anywhere(self, text: str) -> Spans:
        long = [piece for piece in self._pieces if len(piece) >= LOOSE_MIN]
        return [span for flat in _both(text) for piece in long for span in flat.spans_of(piece)]

    def clean_title(self, title: str) -> str:
        """A title: also one made of the beginning of what was said."""
        for flat in _both(title):
            start = flat.plain.rstrip(_CUT)
            if len(start) >= QUOTED_MIN and any(text.startswith(start) for text in self._texts):
                return _ERASED
        spans = self._anywhere(title)
        if spans:
            spans += [span for flat in _both(title) for span in self._at_the_ends(flat)]
        return _without(title, spans) if spans else title

    def _in_line(self, flat: _Flat, quoted: bool, cut: bool) -> Spans:
        """The copies in one quote line."""
        if not flat.plain:
            return []
        if (quoted or len(flat.plain) >= QUOTED_MIN) and flat.plain in self._pieces:
            return [flat.span(0, len(flat.plain))]
        if not quoted:
            return []
        plain = flat.plain.strip(_CUT)
        if len(plain) >= LOOSE_MIN and any(plain in text for text in self._texts):
            return [flat.span(0, len(flat.plain))]
        spans = [span for piece in self._pieces if len(piece) >= LOOSE_MIN for span in flat.spans_of(piece)]
        return spans + self._at_the_ends(flat, cut)

    def _at_the_ends(self, flat: _Flat, cut: bool = False) -> Spans:
        """The first and the last passage of a joined quote, which can begin and end inside what was said."""
        spans: Spans = []
        begins = max((_overlap(text, flat.plain) for text in self._texts), default=0)
        if begins >= LOOSE_MIN and flat.between_words(0, begins):
            spans.append(flat.span(0, begins))
        uncut = flat.plain.rstrip(_CUT)
        ends = max((_overlap(uncut, text) for text in (self._pieces if cut else self._texts)), default=0)
        start = len(uncut) - ends
        if ends >= (QUOTED_MIN if cut else LOOSE_MIN) and flat.between_words(start, len(uncut)):
            spans.append(flat.span(start, len(uncut)))
        return spans
