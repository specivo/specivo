"""Text from a model or an agent, made comparable and safe to store: no control characters, plain spaces."""

from __future__ import annotations

import re
import unicodedata

_SPACE = re.compile(r"\s+")


def strip_controls(value: str, *, keep_lines: bool) -> str:
    """*value* without control or format characters; with *keep_lines* a line break stays, a tab becomes a space.

    A zero-width joiner stays (emoji sequences need it); ``\\r\\n`` and ``\\r`` become ``\\n``.
    """
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    kept = []
    for ch in value:
        category = unicodedata.category(ch)
        if ch == "\n" and keep_lines:
            kept.append(ch)
        elif ch == "\t" or category in ("Zl", "Zp") or ch == "\n":
            kept.append(" ")
        elif category == "Cc" or (category == "Cf" and ch != "‍"):
            continue
        else:
            kept.append(ch)
    return "".join(kept)


def normalise_space(text: str) -> str:
    """*text* with every run of white space as one space, trimmed: the form excerpts are compared in."""
    return _SPACE.sub(" ", text).strip()
