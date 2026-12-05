"""The context pack's token budget: each section's share, the unused part flowing on, and what is left out.

Pure: it sees the ranked items of each section (best first) and their
``tokens``, nothing else. :func:`allocate` walks the sections in order. A
section may spend its share of the budget plus whatever the sections before
it left unused; within it, items are taken best first, an item larger than
what remains is skipped (and counted) and smaller ones after it may still
fit, and at most ``max_items`` are taken. What the section leaves unused
flows to the next one. So the total never exceeds the budget, and a short
section never wastes its share.

Shares are those of the sections asked for, scaled to add up to 1; a
section with no share of its own (``suggested``) only gets what the others
left, unless it is the only one asked for.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol


class Costed(Protocol):
    @property
    def tokens(self) -> int: ...


@dataclass(slots=True)
class Allotment[T: Costed]:
    """What one section got: the items kept, in their order, and how many were left out."""

    name: str
    kept: list[T] = field(default_factory=list)
    omitted: int = 0
    tokens: int = 0


def estimate_tokens(text: str) -> int:
    """Tokens of *text* as the pack counts them: characters / 4, rounded up."""
    return math.ceil(len(text) / 4)


def shares(wanted: Sequence[tuple[str, float]], budget: int) -> dict[str, int]:
    """Each section's own allowance: its share, scaled over the sections asked for, rounded down."""
    total = sum(share for _name, share in wanted)
    if total <= 0:
        return {name: budget if index == 0 else 0 for index, (name, _share) in enumerate(wanted)}
    return {name: math.floor(budget * share / total) for name, share in wanted}


def allocate[T: Costed](
    sections: Sequence[tuple[str, float, Sequence[T]]], budget: int, *, max_items: int
) -> list[Allotment[T]]:
    """Fit the ranked items of *sections* (``(name, share, items)``, in order) into *budget* tokens."""
    allowances = shares([(name, share) for name, share, _items in sections], budget)
    out: list[Allotment[T]] = []
    carry = 0
    for name, _share, items in sections:
        room = allowances[name] + carry
        allotment: Allotment[T] = Allotment(name)
        for item in items:
            if len(allotment.kept) >= max_items or item.tokens > room - allotment.tokens:
                allotment.omitted += 1
                continue
            allotment.kept.append(item)
            allotment.tokens += item.tokens
        carry = room - allotment.tokens
        out.append(allotment)
    return out
