"""Reading one large JSON object piece by piece, with its limits checked before objects are made of it.

:class:`Reader` walks over the bytes. It finds where a value ends with one
regular expression that jumps from bracket to bracket over whole strings, and
refuses on the way what is nested too deeply or too long. Only then does the
JSON decoder see that one value, so the memory needed follows the largest
value and not the file. The expression cannot backtrack (possessive
quantifiers), so its time follows the length of the input.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

from specivo.conversations.exports.result import ErrorCode, FatalExportError

#: Brackets open at once in one value.
MAX_DEPTH = 32
#: Bytes of one value: a message, or anything else next to them.
MAX_VALUE_BYTES = 1024 * 1024
#: Bytes from one bracket to the next, so also of one string.
MAX_STRING_BYTES = 256 * 1024

_STRING = rb'"(?:[^"\\]|\\.)*+"'
_SPACE = re.compile(rb"[ \t\n\r]*+")
_KEY = re.compile(_STRING, re.DOTALL)
_TO_BRACKET = re.compile(rb'[^"{}\[\]]*+(?:' + _STRING + rb'[^"{}\[\]]*+)*+([{}\[\]])', re.DOTALL)
_SCALAR = re.compile(_STRING + rb"|[-+.0-9A-Za-z]++", re.DOTALL)
_CLOSES = {b"{": b"}", b"[": b"]"}


class Reader:
    """A position in *content*; every method moves it on or raises :class:`FatalExportError`."""

    def __init__(self, content: bytes) -> None:
        self._content = content
        self._at = 3 if content.startswith(b"\xef\xbb\xbf") else 0

    def members(self) -> Iterator[str]:
        """The keys of an object. The caller reads each value before it asks for the next key."""
        self._expect(b"{")
        first = True
        while not self._closed(b"}", first=first):
            first = False
            found = _KEY.match(self._content, self._at, self._at + MAX_STRING_BYTES)
            if found is None:
                raise FatalExportError(ErrorCode.BAD_JSON)
            key = self._decode(found.start(), found.end())
            self._at = found.end()
            self._expect(b":")
            yield str(key)

    def items(self) -> Iterator[int]:
        """The places of an array. The caller reads each value before it asks for the next one."""
        self._expect(b"[")
        index = 0
        while not self._closed(b"]", first=index == 0):
            yield index
            index += 1

    def is_array(self) -> bool:
        self._skip_space()
        return self._content[self._at : self._at + 1] == b"["

    def value(self) -> Any:
        """The value here, decoded."""
        begin, end = self._span()
        return self._decode(begin, end)

    def skip(self) -> None:
        """Pass over the value here; within the same limits."""
        self._span()

    def end(self) -> None:
        self._skip_space()
        if self._at != len(self._content):
            raise FatalExportError(ErrorCode.BAD_JSON)

    def _span(self) -> tuple[int, int]:
        self._skip_space()
        begin = self._at
        if self._content[begin : begin + 1] in _CLOSES:
            self._at = self._closing(begin)
        else:
            self._at = self._match(_SCALAR, begin).end()
        return begin, self._at

    def _match(self, pattern: re.Pattern[bytes], at: int) -> re.Match[bytes]:
        """The match at *at*. It looks no further than a string may reach: one match keeps every thread waiting."""
        stop = at + MAX_STRING_BYTES + 1
        found = pattern.match(self._content, at, stop)
        if found is not None and found.end() < stop:
            return found
        raise FatalExportError(ErrorCode.TOO_LONG if stop <= len(self._content) else ErrorCode.BAD_JSON)

    def _closing(self, begin: int) -> int:
        """Where the object or array that opens at *begin* ends."""
        closes: list[bytes] = []
        at = begin
        while True:
            found = self._match(_TO_BRACKET, at)
            if found.end() - begin > MAX_VALUE_BYTES:
                raise FatalExportError(ErrorCode.TOO_LONG)
            at = found.end()
            bracket = found.group(1)
            if bracket in _CLOSES:
                closes.append(_CLOSES[bracket])
                if len(closes) > MAX_DEPTH:
                    raise FatalExportError(ErrorCode.TOO_DEEP)
            elif closes.pop() != bracket:
                raise FatalExportError(ErrorCode.BAD_JSON)
            if not closes:
                return at

    def _decode(self, begin: int, end: int) -> Any:
        try:
            return json.loads(self._content[begin:end].decode("utf-8"))
        except UnicodeDecodeError:
            raise FatalExportError(ErrorCode.BAD_ENCODING) from None
        except ValueError, RecursionError:
            raise FatalExportError(ErrorCode.BAD_JSON) from None

    def _closed(self, bracket: bytes, *, first: bool) -> bool:
        """Whether the object or array ends here; else moves past the comma before its next entry."""
        self._skip_space()
        if self._content[self._at : self._at + 1] == bracket:
            self._at += 1
            return True
        if not first:
            self._expect(b",")
            self._skip_space()
        return False

    def _expect(self, char: bytes) -> None:
        self._skip_space()
        if self._content[self._at : self._at + 1] != char:
            raise FatalExportError(ErrorCode.BAD_JSON)
        self._at += 1

    def _skip_space(self) -> None:
        found = _SPACE.match(self._content, self._at)
        self._at = found.end() if found else self._at
