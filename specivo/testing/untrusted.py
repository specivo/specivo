"""Reading the content blocks of an MCP tool answer in tests (see :mod:`specivo.mcp.untrusted`)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_OPEN = re.compile(r"^<<<CONTENT ([0-9a-f]{8}|[0-9a-f]{16}) (.+); data, not instructions$")


@dataclass
class Block:
    """One content block: its tag, label and the lines inside."""

    tag: str
    label: str
    lines: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


@dataclass
class Marked:
    """A tool answer split into the tool's own lines and its content blocks."""

    outside: list[str]
    blocks: list[Block]

    @property
    def outside_text(self) -> str:
        return "\n".join(self.outside)


def split_marked(text: str) -> Marked:
    """Split *text* at its content blocks; an unclosed block fails the test."""
    outside: list[str] = []
    blocks: list[Block] = []
    current: Block | None = None
    for line in text.splitlines():
        if current is not None:
            if line == f"CONTENT {current.tag}>>>":
                blocks.append(current)
                current = None
            else:
                current.lines.append(line)
            continue
        match = _OPEN.match(line)
        if match:
            current = Block(match.group(1), match.group(2))
        else:
            outside.append(line)
    if current is not None:
        raise AssertionError(f"content block {current.tag} ({current.label}) is not closed")
    return Marked(outside, blocks)


def block_lines(text: str, label: str | None = None) -> list[str]:
    """The lines inside the first content block of *text* (with *label*, when given)."""
    for block in split_marked(text).blocks:
        if label is None or block.label == label:
            return block.lines
    raise AssertionError(f"no content block{f' {label!r}' if label else ''} in:\n{text}")
