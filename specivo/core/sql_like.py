"""Search text as a LIKE pattern."""

from __future__ import annotations


def containing(words: str) -> str:
    """The pattern of a value that holds *words* as typed; use it with ``escape="\\\\"``."""
    escaped = words.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"
