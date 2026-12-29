"""The read model of the link graph: raw edges as the readers make them, and the nodes, edges and graph a read returns.

``entity_link_service`` (the neighbourhood and project reads), ``entity_link_query``
(paths, filters), ``entity_link_nodes`` / ``entity_link_concepts`` (hubs) and
``entity_link_time`` (edge times) build and fill these; ``as_dict`` is the JSON
the REST routes and MCP tools answer with.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from specivo.core.time_window import TimeWindow

# (item type, id) for the item types of ``entity_link_types``, or a structured node of
# ``entity_link_nodes``: ("tag" | "version" | "sprint" | "user", id), ("component" | "metadata",
# (project id, key, value)) and ("commit", "<sha12>") for a hand-entered commit no repository knows.
NodeKey = tuple[str, Any]


@dataclass(slots=True)
class _RawEdge:
    source: NodeKey | None
    target: NodeKey | None
    kind: str
    label: str | None = None
    relation_type: str | None = None
    via_journal_id: int | None = None
    # For a link whose target does not exist: what it names, of which type, in which project.
    broken_ref: str | None = None
    broken_project_id: int | None = None
    broken_target_type: str | None = None
    # What the edge stands for, the same from either end: a relation, a text link or a parent/child
    # pair. None for edges read from one end only (attachments, commits, pull requests).
    identity: tuple[Any, ...] | None = None
    # A repository commit matched from the source issue's ``commits`` metadata: the bare
    # ``commit:<sha12>`` node shown instead when the reader may not see that commit.
    fallback: NodeKey | None = None
    # The own-wiki reading of ``[[KEY:rest]]``: the project ``KEY`` names. Shown only to a reader
    # who may not read that project's wiki (the page renders the cross-project link for the others).
    unless_wiki_of: int | None = None
    # A suggestion rather than a link: a ``similar`` edge, or a ``mentions`` edge below the
    # project's confidence threshold. Read only when suggestions are asked for.
    suggested: bool = False
    method: str | None = None
    # For a ``mentions`` edge: the passage of the source that mentions the concept.
    passage: str | None = None
    # An edge that cites an excerpt of a meeting (``entity_link_meetings``): the excerpt read for its
    # quote, then the first passage's ref (``meeting:ACME/12#p34``), its parts (``p34-p36, p40``) and
    # the quote (all parts in time order, `` … `` between them, cut).
    excerpt_id: int | None = None
    anchor: str | None = None
    excerpt: str | None = None
    quote: str | None = None
    # Whether a quoted message is known only from an export file somebody imported.
    imported: bool = False
    # When the edge came into being (``entity_link_time``). The REST routes and MCP tools always
    # pass a window (an empty one when none is asked for), so their edges carry it; internal reads
    # with ``window=None`` leave it None.
    at: datetime | None = None


@dataclass(slots=True)
class LinkNode:
    ref: str
    type: str
    title: str
    status: str | None
    url: str | None
    project: str | None = None
    # A hub (tag, component, metadata, version, sprint, user): how many items the reader may see point at it.
    degree: int | None = None
    # An issue or wiki page, when asked for: how many files are attached to it.
    attachments: int | None = None
    # An issue read ``as_of`` a time: ``status`` is its status then, and this is that time.
    status_as_of: datetime | None = None
    # A meeting: when it starts, and its transcript's status (``none``, ``imported``, ``verified``).
    date: datetime | None = None
    transcript: str | None = None


@dataclass(slots=True)
class LinkEdge:
    source: str
    target: str
    kind: str
    direction: str | None
    label: str | None = None
    relation_type: str | None = None
    via: str | None = None
    broken: bool = False
    # Where the comment a link is written in is shown; for the web page, not the JSON.
    via_url: str | None = None
    # A suggested link (kind ``similar``, or a low-confidence ``mentions``), not a link anyone made.
    suggested: bool = False
    method: str | None = None
    # For a ``mentions`` edge: the passage that mentions the concept.
    passage: str | None = None
    # For an edge citing an excerpt of a meeting: see ``_RawEdge.anchor``, ``excerpt`` and ``quote``.
    anchor: str | None = None
    excerpt: str | None = None
    quote: str | None = None
    imported: bool = False
    # When the edge came into being; see ``_RawEdge.at``.
    at: datetime | None = None
    # ``link:12``, ``relation:7`` or ``mention:31`` for an edge with a row of its own (``link_provenance``).
    id: str | None = None
    # Where it came from and who confirmed it, as the reader may see it; None for an edge read live.
    provenance: dict[str, Any] | None = None
    # Whether a confirmation names the person it was made for (the ``confirmed`` filter; never written out).
    confirmed_for_person: bool = False


@dataclass(slots=True)
class LinkGraph:
    root: LinkNode | None = None
    nodes: list[LinkNode] = field(default_factory=list)
    edges: list[LinkEdge] = field(default_factory=list)
    truncated: bool = False
    raw_edges: list[tuple[_RawEdge, bool]] = field(default_factory=list)
    # Node ref -> node key, for the root and every node: lets a caller filter or format by key.
    keys: dict[str, NodeKey] = field(default_factory=dict)
    # The time window of the read (``entity_link_time``), when it had one.
    window: TimeWindow | None = None

    def as_dict(self) -> dict[str, Any]:
        out = {
            "root": _node_dict(self.root) if self.root else None,
            "nodes": [_node_dict(n) for n in self.nodes],
            "edges": [_edge_dict(e) for e in self.edges],
            "truncated": self.truncated,
        }
        out.update(self.window.echo() if self.window else {})
        return out


def ids_of(nodes: Iterable[NodeKey], node_type: str) -> set[int]:
    """The ids of the nodes of *node_type* among *nodes*."""
    return {int(node[1]) for node in nodes if node[0] == node_type}


def _node_dict(node: LinkNode) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ref": node.ref,
        "type": node.type,
        "title": node.title,
        "status": node.status,
        "url": node.url,
        "project": node.project,
    }
    if node.degree is not None:
        out["degree"] = node.degree
    if node.attachments is not None:
        out["attachments"] = node.attachments
    if node.status_as_of is not None:
        out["status_as_of"] = node.status_as_of.isoformat()
    if node.date is not None:
        out["date"] = node.date.isoformat()
    if node.transcript is not None:
        out["transcript"] = node.transcript
    return out


def _edge_dict(edge: LinkEdge) -> dict[str, Any]:
    out: dict[str, Any] = {
        "source": edge.source,
        "target": edge.target,
        "kind": edge.kind,
        "direction": edge.direction,
    }
    for name in ("label", "relation_type", "via", "passage", "anchor", "excerpt", "quote", "method"):
        value = getattr(edge, name)
        if value:
            out[name] = value
    if edge.broken:
        out["broken"] = True
    if edge.suggested:
        out["suggested"] = True
    if edge.imported:
        out["imported"] = True
    if edge.at is not None:
        out["at"] = edge.at.isoformat()
    if edge.id is not None:
        out["id"] = edge.id
    if edge.provenance is not None:
        out["provenance"] = edge.provenance
    return out
