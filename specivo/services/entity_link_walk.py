"""The breadth-first walk of a link graph read: the nodes and edges taken so far, and which nodes to expand.

:meth:`EntityLinkService.get_links` reads one hop at a time. :class:`Walk`
takes the edges of a hop (already filtered for the reader and cut to the
window), adds their new far ends within the read's node limit, and returns
the nodes the next hop expands, in the order they were met.

When a hop meets more nodes to expand than a read expands
(``ENTITY_LINKS_MAX_EXPANDED``), :meth:`Walk.strongest` keeps the strongest:
those reached over a typed link or a decision edge first, then over a
relation or parent/child, then over a text link or anything else, and last
over a suggestion only (:func:`edge_tier`; a node counts its strongest edge of
the hop). Within a tier the walk order decides, so the choice is stable, and
the nodes kept keep their walk order.
"""

from __future__ import annotations

from typing import Any

from specivo.models.entity_link import KIND_TYPED_LINK
from specivo.services.entity_link_clients import KIND_WITH_CLIENT
from specivo.services.entity_link_conversations import CHAT_KINDS
from specivo.services.entity_link_decisions import DECISION_KINDS
from specivo.services.entity_link_kinds import KIND_CHILD, KIND_PARENT, KIND_RELATION, KIND_SIMILAR
from specivo.services.entity_link_model import LinkGraph, NodeKey, _RawEdge
from specivo.services.entity_link_nodes import HUB_KINDS_OF, HUB_TYPES
from specivo.services.entity_link_types import CONVERSATION, EXPANDING_TYPES
from specivo.services.entity_link_writers import KIND_WROTE_IN

#: Edge kinds by strength, strongest first; every other kind is in the tier after them, a suggestion last.
_TIERS: tuple[frozenset[str], ...] = (
    frozenset({KIND_TYPED_LINK}) | DECISION_KINDS,
    frozenset({KIND_RELATION, KIND_PARENT, KIND_CHILD}),
)
_OTHER_TIER = len(_TIERS)
_SUGGESTION_TIER = _OTHER_TIER + 1
#: Every kind of edge a chat has.
_KINDS_OF_CHAT = CHAT_KINDS | {KIND_WITH_CLIENT, KIND_WROTE_IN}


def edge_tier(edge: _RawEdge) -> int:
    """How strong *edge* is as a way to its far end: 0 for a typed link or decision edge, higher is weaker."""
    if edge.suggested or edge.kind == KIND_SIMILAR:
        return _SUGGESTION_TIER
    return next((tier for tier, kinds in enumerate(_TIERS) if edge.kind in kinds), _OTHER_TIER)


class Walk:
    """The nodes and edges a breadth-first read has taken so far, within its node limit.

    *leaves*: node types never expanded on the way, whatever kinds were asked for; ``kept`` holds
    the ones the last hop met.
    """

    def __init__(self, root: NodeKey, limit: int, leaves: frozenset[str] = frozenset()) -> None:
        self.root = root
        self.limit = limit
        self.leaves = leaves
        self.kept: list[NodeKey] = []
        self.graph = LinkGraph()
        self.seen_nodes: set[NodeKey] = {root}
        self.seen_edges: set[tuple[Any, ...]] = set()
        self.order: list[NodeKey] = [root]
        # The strongest edge tier (``edge_tier``) of each node the last hop returned to expand.
        self.tiers: dict[NodeKey, int] = {}

    def take(self, edges: list[_RawEdge], hop: int, explicit: frozenset[str]) -> list[NodeKey]:
        """Add the new nodes and edges of one hop; return the nodes to expand on the next."""
        next_frontier: list[NodeKey] = []
        self.tiers = {}
        self.kept = []
        for edge in edges:
            self._take_ends(edge, explicit, next_frontier)
            if self._joins_seen(edge) and first_sighting(self.seen_edges, edge):
                self.graph.raw_edges.append((edge, hop == 0 and self.root in (edge.source, edge.target)))
        return next_frontier

    def _take_ends(self, edge: _RawEdge, explicit: frozenset[str], next_frontier: list[NodeKey]) -> None:
        """Add the ends of *edge* not seen yet, within the node limit; those to expand go to *next_frontier*."""
        tier = edge_tier(edge)
        for endpoint in (edge.source, edge.target):
            if endpoint is None or endpoint in self.seen_nodes:
                self._strengthen(endpoint, tier)
                continue
            if len(self.seen_nodes) - 1 >= self.limit:
                self.graph.truncated = True
                return
            self.seen_nodes.add(endpoint)
            self.order.append(endpoint)
            if endpoint[0] in self.leaves:
                self.kept.append(endpoint)
            elif expands(endpoint, explicit):
                next_frontier.append(endpoint)
                self.tiers[endpoint] = tier

    def _joins_seen(self, edge: _RawEdge) -> bool:
        """Whether both ends of *edge* (those it has) are nodes of the walk."""
        return all(end is None or end in self.seen_nodes for end in (edge.source, edge.target))

    def strongest(self, frontier: list[NodeKey], count: int) -> list[NodeKey]:
        """The *count* strongest nodes of *frontier* (the last :meth:`take`), in walk order (module docstring)."""
        chosen = set(sorted(frontier, key=lambda node: self.tiers.get(node, _SUGGESTION_TIER))[:count])
        return [node for node in frontier if node in chosen]

    def _strengthen(self, node: NodeKey | None, tier: int) -> None:
        """A node met again on this hop over another edge counts its strongest one."""
        if node is not None and node in self.tiers and tier < self.tiers[node]:
            self.tiers[node] = tier


def expands(node: NodeKey, explicit: frozenset[str]) -> bool:
    """Whether a neighbour is read again on the next hop: the items, and hubs whose kind was asked for.

    A chat holds many topics, so it too is a leaf unless one of its kinds (to an item, its client or a writer)
    was asked for.
    """
    if node[0] == CONVERSATION:
        return bool(_KINDS_OF_CHAT & explicit)
    if node[0] in EXPANDING_TYPES:
        return True
    return node[0] in HUB_TYPES and bool(HUB_KINDS_OF[node[0]] & explicit)


def first_sighting(seen: set[tuple[Any, ...]], edge: _RawEdge) -> bool:
    """Whether *edge* is met for the first time; the far end of an edge reads it again on the next hop."""
    if edge.identity is None:
        return True
    if edge.identity in seen:
        return False
    seen.add(edge.identity)
    return True
