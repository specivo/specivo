"""Lazy excerpt bodies: a pack reads an item's own text only when its budget may keep the item's line.

Ranking needs only when each item last changed (``load_texts`` without
bodies). The text an excerpt quotes (a page's version, an issue's
description, a decision's statement, as of the pack's ``as_of``) is read
here, after the sections are ranked: :func:`read_bodies` walks the sections
the way ``context_pack_budget.allocate`` does (each its own share plus what
the sections before it left unused) and, within a section, reads the bodies
of its lines in rank order, ``CONTEXT_PACK_SECTION_MAX_ITEMS`` at a time (one
query per item type), until the section's share is used:

- the lines read so far fill the section's item limit, or
- the room left is smaller than the cheapest unread line could cost (its
  cost without an excerpt), or
- :data:`BODY_BATCHES` batches have been read.

A section that has no room even for its cheapest line reads nothing. A line
whose body was never read is not offered to the budget (its second pass
included) and counts in its section's ``omitted``, like any line the budget
left out. So a pack reads
at most ``BODY_BATCHES x CONTEXT_PACK_SECTION_MAX_ITEMS`` bodies per section,
whatever the size of the neighbourhood; lines read but not kept stay
available to the budget's second pass. Lines without a body (concepts,
passages, people) are complete already.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from specivo.services.context_pack_budget import first_pass, shares
from specivo.services.context_pack_excerpt import load_texts, own_excerpt
from specivo.services.context_pack_model import PackContext, PackItem
from specivo.services.context_pack_sections import line_tokens

#: Batches of bodies a section reads at most.
BODY_BATCHES = 2


@dataclass(slots=True)
class ReadLines:
    """A section's lines the budget may consider (every body read), and how many were left unread."""

    items: list[PackItem]
    unread: int


async def read_bodies(
    ctx: PackContext, sections: Sequence[tuple[str, float, list[PackItem]]], budget: int, *, max_items: int
) -> list[ReadLines]:
    """For each of *sections* (``(name, share, ranked items)``, in order), the lines whose bodies were read."""
    allowances = shares([(name, share) for name, share, _items in sections], budget)
    out: list[ReadLines] = []
    carry = 0
    for name, _share, items in sections:
        room = allowances[name] + carry
        carry = room - await _read_section(ctx, items, room, max_items)
        kept = _readable(items)
        out.append(ReadLines(kept, len(items) - len(kept)))
    return out


async def _read_section(ctx: PackContext, items: list[PackItem], room: int, max_items: int) -> int:
    """Read the bodies of a prefix of *items* (module docstring); what the first pass spends on the kept lines."""
    read = 0
    while True:
        used = _spent(items, room, max_items)
        unread = [item for item in items[read:] if item.body is not None]
        if not unread or room - used < min(item.tokens for item in unread):
            return used
        batch = items[read : read + max_items]
        await _fill(ctx, batch)
        read += len(batch)
        taken = first_pass(_readable(items), room, max_items)[0]
        if taken >= max_items or read >= BODY_BATCHES * max_items:
            return _spent(items, room, max_items)


def _readable(items: list[PackItem]) -> list[PackItem]:
    """The lines the budget may consider: those with no body left to read."""
    return [item for item in items if item.body is None]


def _spent(items: list[PackItem], room: int, max_items: int) -> int:
    """What ``allocate``'s first pass spends on the lines it may consider."""
    return first_pass(_readable(items), room, max_items)[1]


async def _fill(ctx: PackContext, batch: Sequence[PackItem]) -> None:
    """Read the bodies of *batch* (one query per item type) and set each line's excerpt and cost."""
    keys = [item.body for item in batch if item.body is not None]
    if not keys:
        return
    texts = await load_texts(ctx.session, keys, as_of=ctx.window.as_of)
    for item in batch:
        if item.body is None:
            continue
        text = texts.get(item.body)
        item.excerpt = own_excerpt(item.body, text.text if text is not None else "", ctx.root_names)
        item.tokens = line_tokens(item)
        item.body = None
