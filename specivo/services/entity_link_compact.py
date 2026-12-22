"""Compact text of a link graph or a path, for agents: one line per edge.

``SRC -kind-> DST "title"``, refs as a user types them. A node's title (and
status, degree, files) is written the first time the node appears, right
after its ref, so ``ACME-3 "Login fails" [Open] -relation:blocks-> ACME-1``
reads the same as an outgoing edge. The first line names the root and says
when the read was truncated.

An edge citing an excerpt of a meeting names its passages after the meeting
(``(p34-p36, p40)``); the quote itself is not written here (the MCP tool puts
the quotes in a content block after the lines).

An edge with a time (``entity_link_time``; every REST and MCP read) ends
with it (`` @2026-11-10T08:15Z``), then with its provenance when that says
more than "a person or a text made it" (``{rule:glossary}``,
``{llm 0.72 unconfirmed}``, ``{agent for alex}``; ``link_provenance.note``); a read with an active window adds the
window to the first line; with
``as_of``, the first line also says what it means (removed links are not
brought back), and issue statuses are those of that time.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from specivo.core.time_window import TimeWindow
from specivo.services.link_provenance import note

if TYPE_CHECKING:
    from specivo.services.entity_link_model import LinkEdge, LinkGraph, LinkNode
    from specivo.services.entity_link_query import PathResult


def short_time(moment: datetime) -> str:
    """``2026-11-10T08:15Z``: a time in UTC to the minute."""
    aware = moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)
    return aware.astimezone(UTC).strftime("%Y-%m-%dT%H:%MZ")


def _label(node: LinkNode | None, ref: str) -> str:
    if node is None:
        return ref
    text = ref
    if node.title and node.title != ref and not ref.endswith("/" + node.title):
        text += ' "' + node.title.replace('"', "'") + '"'
    if node.status:
        text += f" [{node.status}]"
    if node.degree is not None:
        text += f" (degree {node.degree})"
    if node.attachments:
        text += f" (files {node.attachments})"
    return text


class _Writer:
    """Writes refs, adding a node's title the first time it is named."""

    def __init__(self, nodes: Iterable[LinkNode], shown: Iterable[str] = ()) -> None:
        self.nodes = {n.ref: n for n in nodes}
        self.shown = set(shown)

    def node(self, ref: str) -> str:
        if ref in self.shown:
            return ref
        self.shown.add(ref)
        return _label(self.nodes.get(ref), ref)

    def edge(self, edge: LinkEdge) -> str:
        source = self.node(edge.source)
        target = f"{edge.target} (broken)" if edge.broken else self.node(edge.target)
        line = f"{source} -{_kind(edge)}-> {target}{_notes(edge)}"
        marker = note(edge.provenance, edge.label)
        return f"{line} {marker}" if marker else line


def _kind(edge: LinkEdge) -> str:
    """The edge's kind as a line names it: the score of a suggestion, the type of a typed, decision or passage
    link, the confidence of a mention, a relation's type."""
    if edge.suggested or edge.kind in ("typed_link", "mentions", "decision_link") or edge.excerpt:
        return f"{edge.kind}:{edge.label}" if edge.label else edge.kind
    return f"{edge.kind}:{edge.relation_type}" if edge.relation_type else edge.kind


def _notes(edge: LinkEdge) -> str:
    """`` (in ACME-1#3)``, `` (p2, p4)``, `` (suggested)`` and `` @time``, those that apply."""
    notes = [
        f" (in {edge.via})" if edge.via else "",
        f" ({edge.excerpt})" if edge.excerpt else "",
        " (suggested)" if edge.suggested else "",
        f" ({edge.method})" if edge.method else "",
        f" @{short_time(edge.at)}" if edge.at is not None else "",
    ]
    return "".join(notes)


def _window_note(window: TimeWindow | None) -> str:
    """``, since 2026-11-15T00:00Z, until ...`` or ``, as of ... (created_before: ...)``; empty without a window."""
    if window is None or not window.active:
        return ""
    parts = [
        f"{name} {short_time(value)}"
        for name, value in (("since", window.since), ("until", window.until), ("as of", window.as_of))
        if value is not None
    ]
    note = ", " + ", ".join(parts)
    if window.semantics:
        note += f" ({window.semantics}: links removed since are not shown)"
    return note


def compact_edges(graph: LinkGraph) -> list[str]:
    """One line per edge of *graph*; the root counts as already shown."""
    writer = _Writer(graph.nodes, [graph.root.ref] if graph.root else [])
    lines = [writer.edge(e) for e in graph.edges]
    lines += [_label(n, n.ref) for n in graph.nodes if n.ref not in writer.shown]
    return lines


def compact_graph(graph: LinkGraph) -> str:
    """The header line (root, counts, truncated, window) and one line per edge."""
    root = _label(graph.root, graph.root.ref) if graph.root else "(none)"
    head = f"root: {root} ({len(graph.nodes)} nodes, {len(graph.edges)} edges"
    head += ", truncated" if graph.truncated else ""
    head += _window_note(graph.window) + ")"
    return "\n".join([head, *compact_edges(graph)])


def compact_path(result: PathResult) -> str:
    """``path: A -> B, N hops`` and the edges in order, or ``path: none (reason)``."""
    start = result.root.ref if result.root else "?"
    goal = result.to.ref if result.to else "?"
    note = _window_note(result.window)
    if result.edges is None or result.nodes is None:
        return f"path: {start} -> {goal}: none ({result.reason}, {result.explored} nodes explored{note})"
    writer = _Writer(result.nodes)
    head = f"path: {start} -> {goal}, {len(result.edges)} hops{note}"
    if not result.edges:
        return "\n".join([head, writer.node(start)])
    return "\n".join([head, *(writer.edge(e) for e in result.edges)])
