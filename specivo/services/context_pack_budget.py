"""The context pack's token budget: each section's share, the unused part flowing on, and what is left out.

Pure: it sees the ranked items of each section (best first) and their
``tokens``, nothing else. :func:`allocate` walks the sections in order. A
section may spend its share of the budget plus whatever the sections before
it left unused; within it, items are taken best first, an item larger than
what remains is skipped and smaller ones after it may still fit, and at
most ``max_items`` are taken. What the section leaves unused flows to the
next one. A second pass then offers what is still unused after the last
section to the items skipped so far, sections in order and best first, so
an early section that overflowed takes the room a later short one left.
So the total never exceeds the budget, and a short section never wastes its
share. An item left out after both passes counts in ``omitted``.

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
    taken: list[list[bool]] = []
    spent: list[int] = []
    carry = 0
    for name, _share, items in sections:
        room = allowances[name] + carry
        flags, used = _fill(items, [False] * len(items), room, max_items)
        taken.append(flags)
        spent.append(used)
        carry = room - used
    left = budget - sum(spent)
    for index, (_name, _share, items) in enumerate(sections):
        if left <= 0:
            break
        taken[index], used = _fill(items, taken[index], left, max_items, already=spent[index])
        left -= used - spent[index]
        spent[index] = used
    return [
        Allotment(
            name,
            kept=[item for item, keep in zip(items, flags, strict=True) if keep],
            omitted=flags.count(False),
            tokens=used,
        )
        for (name, _share, items), flags, used in zip(sections, taken, spent, strict=True)
    ]


def first_pass[T: Costed](items: Sequence[T], room: int, max_items: int) -> tuple[int, int]:
    """How many of *items* one section's first pass takes into *room*, and the tokens they use (as :func:`allocate`)."""
    flags, used = _fill(items, [False] * len(items), room, max_items)
    return flags.count(True), used


def _fill[T: Costed](
    items: Sequence[T], flags: list[bool], room: int, max_items: int, *, already: int = 0
) -> tuple[list[bool], int]:
    """Take the items not yet taken, best first, while they fit *room* (beyond *already*) and the item limit."""
    flags = list(flags)
    used, count = already, flags.count(True)
    for index, item in enumerate(items):
        if flags[index] or count >= max_items or item.tokens > room - (used - already):
            continue
        flags[index] = True
        used += item.tokens
        count += 1
    return flags, used
