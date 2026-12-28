"""Finding what an erased person said in a text somebody else wrote, and putting ``[erased]`` in its place.

Pure text work: no database. The words come from the transcript, the text is
an issue's, a decision's or a meeting's. A quote copied by Specivo stands in
Markdown quote lines (``> ``), with its punctuation escaped, and may be cut
with an ellipsis or join several passages in one line. A person may have
copied the words as they were, or put them in a sentence.

What counts as a copy depends on where it stands, because short sentences
("Yes, please") are said by many:

- the whole text, or a whole quote line: whatever its length;
- a part of a quote line, or a quote line that is a part of what was said:
  from :data:`QUOTED_MIN` characters;
- a whole line outside a quote: likewise;
- anywhere else in a text: from :data:`LOOSE_MIN` characters;
- the title made of the beginning of what was said: from :data:`QUOTED_MIN`.

Case, spacing, escapes and the invisible mark Specivo puts after ``@`` do not
matter. A paraphrase or a translation is not found.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import cached_property

from specivo.conversations import api as conversations

QUOTED_MIN = 8
LOOSE_MIN = 20

_ERASED = conversations.ERASED_PLACEHOLDER
_ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#!|<>~=+.-])")
_QUOTE = re.compile(r"^(\s*(?:>\s?)+)(.*)$")
_QUOTE_MARKS = re.compile(r"^\s*(?:>\s?)+", re.MULTILINE)
_JOINER = "\u2060"
_CUT = " .\u2026"


def _plain(text: str) -> str:
    """*text* as it was said: no escapes, one space between words, one case."""
    return " ".join(_ESCAPE.sub(r"\1", text).replace(_JOINER, "").casefold().split())


def _unquoted(text: str) -> str:
    return _plain(_QUOTE_MARKS.sub("", text))


def _pattern(words: str) -> re.Pattern[str]:
    """*words* however they are escaped, spaced and broken into quote lines."""
    said = "".join(_ESCAPE.sub(r"\1", words).replace(_JOINER, ""))
    tokens = ["".join(rf"\\?{re.escape(char)}{_JOINER}?" for char in token) for token in said.split()]
    return re.compile(r"(?:\s|>)+".join(tokens), re.IGNORECASE)


class ErasedWords:
    """What the person said, ready to be looked for."""

    def __init__(self, words: Iterable[str]) -> None:
        self._said = [word for word in dict.fromkeys(words) if word.strip()]

    @cached_property
    def _texts(self) -> set[str]:
        return {_plain(word) for word in self._said}

    @cached_property
    def _lines(self) -> set[str]:
        return {plain for word in self._said for line in word.splitlines() if (plain := _plain(line))}

    @cached_property
    def _loose(self) -> list[tuple[str, str]]:
        """What is looked for anywhere: whole texts and their lines, the longest first, as said and plain."""
        pieces = {piece for word in self._said for piece in (word, *word.splitlines())}
        found = [(piece, _plain(piece)) for piece in pieces]
        return sorted((p for p in found if len(p[1]) >= LOOSE_MIN), key=lambda p: (-len(p[1]), p[1]))

    def clean(self, text: str | None) -> str | None:
        """*text* with ``[erased]`` in place of every copy; the same text when it has none."""
        if not text or not self._said:
            return text
        there = _unquoted(text)
        if there in self._texts:
            return _ERASED
        for said, plain in self._loose:
            if plain in there:
                text = _pattern(said).sub(lambda _match: _ERASED, text)
                there = _unquoted(text)
        return "\n".join(self._clean_line(line) for line in text.split("\n"))

    def clean_title(self, title: str) -> str:
        """A title: also one made of the beginning of what was said."""
        start = _plain(title).rstrip(_CUT)
        if len(start) >= QUOTED_MIN and any(text.startswith(start) for text in self._texts):
            return _ERASED
        return self.clean(title) or title

    def _clean_line(self, line: str) -> str:
        quote = _QUOTE.match(line)
        if quote is None:
            plain = _plain(line)
            return _ERASED if len(plain) >= QUOTED_MIN and plain in self._lines else line
        marks, content = quote.groups()
        plain = _plain(content)
        if plain in self._lines or plain in self._texts:
            return f"{marks}{_ERASED}"
        part = plain.strip(_CUT)
        if len(part) >= QUOTED_MIN and any(part in text for text in self._texts):
            return f"{marks}{_ERASED}"
        return f"{marks}{self._without_parts(content, plain)}"

    def _without_parts(self, content: str, plain: str) -> str:
        for said in sorted(self._lines, key=len, reverse=True):
            if len(said) >= QUOTED_MIN and said in plain:
                content = _pattern(said).sub(lambda _match: _ERASED, content)
        return content

    def clean_json(self, value: object) -> object:
        """Every string of a JSON value, cleaned; keys stay."""
        if isinstance(value, str):
            return self.clean(value)
        if isinstance(value, list):
            return [self.clean_json(item) for item in value]
        if isinstance(value, dict):
            return {key: self.clean_json(item) for key, item in value.items()}
        return value
