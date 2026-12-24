"""Pure rules of the context pack follow-ups: lazy excerpt bodies and the strongest second-hop middles."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

import pytest

from specivo.core.time_window import TimeWindow
from specivo.services import context_pack_bodies
from specivo.services.context_pack_bodies import BODY_BATCHES, read_bodies
from specivo.services.context_pack_budget import allocate
from specivo.services.context_pack_excerpt import ItemText
from specivo.services.context_pack_model import PackItem
from specivo.services.context_pack_sections import line_tokens
from specivo.services.entity_link_decisions import DECISION_KINDS
from specivo.services.entity_link_model import NodeKey, _RawEdge
from specivo.services.entity_link_walk import Walk, edge_tier

pytestmark = pytest.mark.unit

MAX_ITEMS = 25


@dataclass
class _Ctx:
    """What ``read_bodies`` reads of a pack context."""

    session: object = None
    window: TimeWindow = field(default_factory=TimeWindow)
    root_names: list[str] = field(default_factory=lambda: ["ROOT-1"])


def _items(count: int, *, title: str = "Item", start: int = 0) -> list[PackItem]:
    out = []
    for number in range(start, start + count):
        item = PackItem(
            ref=f"ACME-{number}",
            type="issue",
            title=f"{title} {number}",
            status="New",
            url=None,
            updated_at=None,
            why=["relation:relates"],
            provenance=None,
            state="confirmed",
            score=1.0,
            hop=1,
            excerpt="",
            body=("issue", number),
        )
        item.tokens = line_tokens(item)
        out.append(item)
    return out


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[list[NodeKey]]:
    """Every batch of bodies read, as the keys asked for; each text is 200 characters."""
    batches: list[list[NodeKey]] = []

    async def _load_texts(_session, nodes, *, bodies=True, as_of: datetime | None = None):
        assert bodies
        batches.append(list(nodes))
        return {node: ItemText("word " * 40, None) for node in nodes}

    monkeypatch.setattr(context_pack_bodies, "load_texts", _load_texts)
    return batches


async def test_a_section_that_fills_its_item_limit_reads_one_batch(reads):
    items = _items(60)
    [lines] = await read_bodies(_Ctx(), [("issues", 1.0, items)], 20_000, max_items=MAX_ITEMS)
    assert [len(batch) for batch in reads] == [MAX_ITEMS]
    assert len(lines.items) == MAX_ITEMS and lines.unread == 60 - MAX_ITEMS
    assert all(item.excerpt and item.body is None for item in lines.items)


async def test_a_section_stops_when_no_unread_line_could_fit(reads):
    # Each line costs over 100 tokens even without its excerpt: two fit in 500, and the room left is too small.
    items = _items(60, title="t" * 400)
    [lines] = await read_bodies(_Ctx(), [("issues", 1.0, items)], 500, max_items=MAX_ITEMS)
    assert [len(batch) for batch in reads] == [MAX_ITEMS]
    assert lines.unread == 60 - MAX_ITEMS


async def test_a_section_reads_at_most_its_batches(reads):
    # The best lines are too large to fit, the next ones fit but leave room: the reads stop at the batch limit.
    items = _items(MAX_ITEMS, title="t" * 8_000) + _items(100, start=MAX_ITEMS)
    [lines] = await read_bodies(_Ctx(), [("issues", 1.0, items)], 1_000, max_items=MAX_ITEMS)
    assert [len(batch) for batch in reads] == [MAX_ITEMS] * BODY_BATCHES
    assert lines.unread == len(items) - BODY_BATCHES * MAX_ITEMS
    kept = allocate([("issues", 1.0, lines.items)], 1_000, max_items=MAX_ITEMS)[0].kept
    assert kept and all(item.ref != "ACME-0" for item in kept)


async def test_a_short_section_reads_every_body_and_allocates_as_before(reads):
    first, second = _items(5), _items(8)
    read = await read_bodies(_Ctx(), [("specs", 0.5, first), ("issues", 0.5, second)], 4_000, max_items=MAX_ITEMS)
    assert [lines.unread for lines in read] == [0, 0]
    allotments = allocate([("specs", 0.5, read[0].items), ("issues", 0.5, read[1].items)], 4_000, max_items=MAX_ITEMS)
    assert [len(a.kept) for a in allotments] == [5, 8]


async def test_lines_without_a_body_are_never_read_or_dropped(reads):
    items = _items(30)
    for item in items:
        item.body = None
    [lines] = await read_bodies(_Ctx(), [("glossary", 1.0, items)], 4_000, max_items=MAX_ITEMS)
    assert reads == [] and len(lines.items) == 30 and lines.unread == 0


def _edge(target: NodeKey, kind: str, number: int) -> _RawEdge:
    return _RawEdge(source=("issue", 0), target=target, kind=kind, identity=(kind, number))


def test_the_strongest_middles_are_expanded_in_walk_order():
    decision_kind = sorted(DECISION_KINDS)[0]
    edges = [_edge(("issue", n), "relation", n) for n in range(1, 61)]
    edges += [_edge(("issue", 100), "typed_link", 100), _edge(("issue", 50), decision_kind, 500)]
    edges += [_edge(("wiki_page", 7), "wiki_link", 7)]
    walk = Walk(("issue", 0), 200)
    frontier = walk.take(edges, 0, frozenset())
    assert len(frontier) == 62
    chosen = walk.strongest(frontier, 50)
    # The typed link and the decision edge first (issue 50 is strong over its second edge), then relations in
    # walk order; the page reached over a text link only is left out.
    assert ("issue", 100) in chosen and ("issue", 50) in chosen and ("wiki_page", 7) not in chosen
    assert chosen == [("issue", n) for n in range(1, 49)] + [("issue", 50), ("issue", 100)]


def test_edge_tiers():
    decision_kind = sorted(DECISION_KINDS)[0]
    tiers = [
        edge_tier(_RawEdge(source=None, target=None, kind=kind))
        for kind in ("typed_link", decision_kind, "parent", "relation", "wiki_link", "tagged")
    ]
    assert tiers == [0, 0, 1, 1, 2, 2]
    assert edge_tier(_RawEdge(source=None, target=None, kind="similar", suggested=True)) == 3


async def test_a_section_without_room_for_its_cheapest_line_reads_nothing(reads):
    # The first section spends nearly the whole budget; the suggestions (no share) have no room left.
    first, second = _items(1, title="t" * 1_600), _items(30, title="t" * 400, start=10)
    read = await read_bodies(_Ctx(), [("specs", 1.0, first), ("suggested", 0.0, second)], 500, max_items=MAX_ITEMS)
    assert [len(batch) for batch in reads] == [1]
    assert read[1].items == [] and read[1].unread == 30


async def test_the_carry_between_sections_matches_the_allocation(reads):
    # The first section stops after one batch (its item limit); what it leaves flows to the second.
    first, second = _items(60), _items(40, start=100)
    read = await read_bodies(_Ctx(), [("specs", 0.5, first), ("issues", 0.5, second)], 6_000, max_items=MAX_ITEMS)
    allotments = allocate([("specs", 0.5, read[0].items), ("issues", 0.5, read[1].items)], 6_000, max_items=MAX_ITEMS)
    assert read[0].unread == 60 - MAX_ITEMS
    assert [len(a.kept) for a in allotments] == [MAX_ITEMS, MAX_ITEMS]
    assert sum(a.tokens for a in allotments) <= 6_000


def test_a_node_met_again_over_a_stronger_edge_moves_up_a_tier():
    edges = [_edge(("issue", n), "wiki_link", n) for n in range(1, 4)]
    edges += [_RawEdge(source=("issue", 0), target=("issue", 3), kind="similar", suggested=True, identity=("s", 3))]
    edges += [_edge(("issue", 3), "typed_link", 30)]
    walk = Walk(("issue", 0), 200)
    frontier = walk.take(edges, 0, frozenset())
    assert walk.strongest(frontier, 1) == [("issue", 3)]
