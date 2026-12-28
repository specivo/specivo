"""The neighbourhood a context pack ranks: two link graph reads for the reader, and the way to each item.

Both reads go through :meth:`EntityLinkService.get_links` with the caller as
the reader (one ``GraphReader`` shared by both), so every item, edge and count
here is one the reader may see, and the reads filter before they cap:

1. **First hop**, every kind the pack uses: text links, typed links,
   relations, parent and child, the decision log's edges, the meetings and
   chats that discussed the root (``discussed_in``) or where it was asked for
   (``requested_in``), for those the reader may open (their quotes are the
   ``passages`` section;
   whose people the people section counts), the concepts the root mentions
   (``mentions``) and, at AI level 1, the root's open suggestions
   (``similar``). Attachments, commits, pull requests and hubs
   are not read.
2. **Second hop**, only over typed links, the decision log's edges and
   parent/child (``depth=2`` with those kinds): an item first met there is
   two hops away, reached over two allowed edges.

Each item keeps the best way to it (:func:`best_way`): the steps (one or
two edges, each with its provenance) whose weight times confidence is
highest; among equals, the one whose ``why`` sorts first, so the result never
depends on the order a read returns edges in. A real way (a link) always
replaces an open suggestion to the same item. The ``why`` of a line is that way's
edge kinds, each read from where its step starts: ``["typed_link:documented_by"]``
(the item documents the root), ``["parent", "typed_link:implements"]`` (the
parent implements the item). Relation types are read the same way.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import CONTEXT_PACK_HOP1_LIMIT, CONTEXT_PACK_HOP2_LIMIT
from specivo.core.time_window import TimeWindow
from specivo.models.entity_link import KIND_MENTION, KIND_TYPED_LINK, KIND_WIKI_LINK
from specivo.models.user import User
from specivo.services.context_pack_score import Step, confidence, kind_weight
from specivo.services.entity_link_concepts import KIND_MENTIONS, NODE_CONCEPT
from specivo.services.entity_link_conversations import KIND_REQUESTED_IN
from specivo.services.entity_link_decisions import DECISION_KINDS, KIND_SUPERSEDES
from specivo.services.entity_link_kinds import KIND_CHILD, KIND_PARENT, KIND_RELATION, KIND_SIMILAR
from specivo.services.entity_link_meetings import KIND_DISCUSSED_IN
from specivo.services.entity_link_model import LinkEdge, LinkGraph, LinkNode, NodeKey
from specivo.services.entity_link_types import CONVERSATION, DECISION, ISSUE, MEETING, WIKI_PAGE

#: What the second hop may step over: typed links, the decision log, parent and child.
SECOND_HOP_KINDS = frozenset({KIND_TYPED_LINK, KIND_PARENT, KIND_CHILD}) | DECISION_KINDS
#: What the first hop reads (``similar`` is added at AI level 1).
FIRST_HOP_KINDS = SECOND_HOP_KINDS | {
    KIND_WIKI_LINK,
    KIND_MENTION,
    KIND_RELATION,
    KIND_MENTIONS,
    KIND_DISCUSSED_IN,
    KIND_REQUESTED_IN,
}
#: The node types a pack keeps; anything else a read returns is left out (meetings and chats feed the people section).
PACKED_TYPES = frozenset({ISSUE, WIKI_PAGE, DECISION, NODE_CONCEPT, MEETING, CONVERSATION})


@dataclass(slots=True)
class Candidate:
    """One item of the neighbourhood and the best way to it from the root."""

    key: NodeKey
    node: LinkNode
    steps: list[Step]
    # When the last edge of the way came into being (``at``); the recency of an item without a time of its own.
    at: datetime | None = None
    # An open suggested link to the root (kind ``similar``), with its raw cosine; never a link.
    suggested: bool = False
    similar_score: float | None = None
    # A concept: the passage of the root that mentions it.
    passage: str | None = None

    @property
    def hop(self) -> int:
        return len(self.steps)

    @property
    def why(self) -> list[str]:
        return [step.why for step in self.steps]


@dataclass(slots=True)
class Neighbourhood:
    root: LinkNode
    candidates: dict[NodeKey, Candidate] = field(default_factory=dict)
    # The graph reads were cut at their limit somewhere.
    truncated: bool = False

    def of_type(self, *types: str, suggested: bool = False) -> list[Candidate]:
        return [c for c in self.candidates.values() if c.key[0] in types and c.suggested is suggested]


def strength(steps: list[Step], *, to_decision: bool) -> float:
    """Weight times confidence of a way (no recency, no hop): what :func:`best_way` compares."""
    value = 1.0
    for index, step in enumerate(steps):
        value *= kind_weight(step, to_decision=to_decision and index == len(steps) - 1) * confidence(step)
    return value


def best_way(ways: Iterable[list[Step]], *, to_decision: bool) -> list[Step]:
    """The strongest of *ways* (lists of steps); among equals, the one whose ``why`` sorts first."""
    return min(ways, key=lambda way: (-strength(way, to_decision=to_decision), _way_key(way)), default=[])


def _way_key(way: list[Step]) -> tuple[str, ...]:
    """A stable order between equally strong ways: their steps' ``why``, then their origins."""
    whys = tuple(step.why for step in way)
    origins = tuple(str((step.provenance or {}).get("origin", "")) for step in way)
    return (*whys, *origins)


def step_of(edge: LinkEdge, here: str) -> Step:
    """The step *edge* makes from the node with ref *here*, labelled as seen from there."""
    kind, label, inbound = edge.kind, None, False
    if kind in (KIND_PARENT, KIND_CHILD):
        # ``parent`` points from the child to its parent, ``child`` from the parent to the child.
        from_here = edge.source == here
        kind = KIND_PARENT if (kind == KIND_PARENT) == from_here else KIND_CHILD
    elif kind == KIND_RELATION:
        # Read from *here* (the root), so the type is as seen from it: ``blocked`` for its blocker.
        label = edge.relation_type
    elif kind == KIND_TYPED_LINK or kind in DECISION_KINDS:
        label = edge.label
        # Typed links and ``supersedes`` point one way; ``why`` names them as seen from *here*.
        inbound = kind in (KIND_TYPED_LINK, KIND_SUPERSEDES) and edge.target == here and edge.source != here
    mention = _float(edge.label) if kind == KIND_MENTIONS else None
    return Step(kind, label, edge.provenance, mention, inbound)


def _float(text: str | None) -> float | None:
    try:
        return float(text) if text else None
    except ValueError:
        return None


def _other(edge: LinkEdge, here: str) -> str | None:
    if edge.broken:
        return None
    if edge.source == here:
        return edge.target
    return edge.source if edge.target == here else None


async def gather(
    session: AsyncSession,
    user: User,
    root: NodeKey,
    *,
    window: TimeWindow,
    suggestions: bool,
) -> Neighbourhood:
    """The items around *root* that *user* may see, each with its best way; see the module docstring."""
    from specivo.services.entity_link_reader import GraphReader
    from specivo.services.entity_link_service import EntityLinkService  # the reader both reads share

    service = EntityLinkService()
    reader = GraphReader(session, user)
    kinds = FIRST_HOP_KINDS | ({KIND_SIMILAR} if suggestions else frozenset())
    first = await service.get_links(
        session, user, root, kinds=kinds, limit=CONTEXT_PACK_HOP1_LIMIT, reader=reader, window=window
    )
    second = await service.get_links(
        session,
        user,
        root,
        depth=2,
        kinds=SECOND_HOP_KINDS,
        limit=CONTEXT_PACK_HOP2_LIMIT,
        reader=reader,
        window=window,
    )
    if first.root is None:  # the caller resolved a root the reader may see; only a concurrent delete gets here
        from specivo.core.exceptions import NotFoundError

        raise NotFoundError("Item not found")
    hood = Neighbourhood(first.root, truncated=first.truncated or second.truncated)
    _first_hop(hood, first)
    _second_hop(hood, second)
    return hood


Ways = dict[str, list[tuple[list[Step], LinkEdge]]]


def _neighbours(graph: LinkGraph, here: str) -> dict[str, list[LinkEdge]]:
    """The edges of *graph* that join *here* to another listed node, by that node's ref."""
    nodes = {node.ref for node in graph.nodes}
    out: dict[str, list[LinkEdge]] = {}
    for edge in graph.edges:
        other = _other(edge, here)
        if other is not None and other in nodes:
            out.setdefault(other, []).append(edge)
    return out


def _keep_best(hood: Neighbourhood, graph: LinkGraph, ways: Ways) -> None:
    """Add each ref of *ways* as a candidate over its strongest way."""
    nodes = {node.ref: node for node in graph.nodes}
    for ref, options in ways.items():
        key = graph.keys[ref]
        way = best_way((steps for steps, _edge in options), to_decision=key[0] == DECISION)
        # Equal ways over different edges: the newest edge, then its id, whatever order the read gave.
        edge = max((e for steps, e in options if _way_key(steps) == _way_key(way)), key=_edge_order)
        hood.candidates[key] = Candidate(key, nodes[ref], way, at=edge.at, passage=edge.passage)


def _edge_order(edge: LinkEdge) -> tuple[float, str]:
    return (edge.at.timestamp() if edge.at else float("-inf"), str(edge.id or ""))


def _first_hop(hood: Neighbourhood, graph: LinkGraph) -> None:
    """The root's neighbours over every kind read; its open suggestions apart, as suggestions."""
    here = hood.root.ref
    ways: Ways = {}
    similar: list[tuple[str, LinkEdge]] = []
    for ref, edges in _neighbours(graph, here).items():
        if graph.keys[ref][0] not in PACKED_TYPES:
            continue
        for edge in edges:
            if edge.kind == KIND_SIMILAR:
                similar.append((ref, edge))
            else:
                ways.setdefault(ref, []).append(([step_of(edge, here)], edge))
    _keep_best(hood, graph, ways)
    nodes = {node.ref: node for node in graph.nodes}
    for ref, edge in similar:
        key = graph.keys[ref]
        if key not in hood.candidates and key[0] in (ISSUE, WIKI_PAGE) and nodes[ref].project == hood.root.project:
            hood.candidates[key] = Candidate(
                key, nodes[ref], [Step(KIND_SIMILAR)], at=edge.at, suggested=True, similar_score=_float(edge.label)
            )


def _second_hop(hood: Neighbourhood, graph: LinkGraph) -> None:
    """Items first met on the second hop, each over the strongest pair of allowed edges."""
    here = hood.root.ref
    firsts = {
        ref: best_way(([step_of(edge, here)] for edge in edges), to_decision=graph.keys[ref][0] == DECISION)
        for ref, edges in _neighbours(graph, here).items()
    }
    ways: Ways = {}
    for middle, first in firsts.items():
        for far, edges in _neighbours(graph, middle).items():
            if _new_far(hood, graph, far, firsts):
                ways.setdefault(far, []).extend(([*first, step_of(edge, middle)], edge) for edge in edges)
    _keep_best(hood, graph, ways)


def _new_far(hood: Neighbourhood, graph: LinkGraph, far: str, firsts: dict[str, list[Step]]) -> bool:
    """Whether *far* is an item to reach on the second hop: not the root or a neighbour, not already linked."""
    key = graph.keys[far]
    if far == hood.root.ref or far in firsts or key[0] not in PACKED_TYPES:
        return False
    existing = hood.candidates.get(key)
    return existing is None or existing.suggested  # a link replaces a suggestion, never another link
