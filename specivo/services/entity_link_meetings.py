"""Meetings in the link graph: the issues and pages a meeting discussed, and the version or sprint it was held for.

A meeting is a node of type ``meeting`` (``entity_link_types.MeetingType``:
``meeting:ACME/12``, its title and status). Two edge kinds reach it here:

- ``discussed_in``: from an issue or a wiki page to a meeting that discussed
  it. Read from two tables in place, never copied into ``entity_links``:

  - ``meeting_links`` (the meeting attached to the item): id
    ``meeting_link:<row id>``, provenance from that row;
  - ``passage_links`` (an excerpt of the meeting's transcript linked to the
    item; a rejected rule link is none): id ``passage_link:<row id>``, the
    link type as ``label`` (``discussed``, ``created_from``, ``action_for``),
    provenance from that row, and the excerpt it cites: ``anchor`` (the ref
    of its first passage, ``meeting:ACME/12#p34``), ``excerpt`` (its parts,
    ``p34-p36, p40``) and ``quote`` (the words of every part in time order,
    `` … `` between parts (``passage_link_reads.quote_text``), cut to :data:`GRAPH_QUOTE_MAX_CHARS`).

- ``held_for``: from a meeting to its version or sprint (``version:`` /
  ``sprint:`` hubs), read live from the meeting's row: no id, no provenance.

A chat is ``entity_link_conversations``. A decision taken in a meeting reaches it over ``decided_in``
(``entity_link_decisions``), with the same three citation fields when its
source is an excerpt (:func:`cite_excerpts`); a person who spoke in it over
``spoke_in`` (``entity_link_speakers``, an opt-in people edge).

Directions
----------
An issue or a page reads its ``discussed_in`` edges whatever the direction,
and so does a meeting (they belong to both ends, like a decision's links).
``held_for`` goes out of the meeting only.

Visibility before every limit
-----------------------------
One query per table for the whole frontier, each keeping in SQL, before its
``LIMIT``, only what the reader may see: meetings the reader may open (the
meetings' one read rule, ``meeting_visibility.visible_meetings_clause``,
which also binds an agent by the person it acts for) and issues and live
pages the reader may see (``DecisionEdges.item_clause``). A meeting the
reader may not open therefore gives no node, no edge, no quote and takes no
place under the cap, exactly like one that does not exist; the reader's own
filter (``entity_link_reader.GraphReader``) checks every end again. Every edge
carries the meeting's start as its time (``at``), and a read's window bounds
it in SQL (``since``, ``until``, ``as_of``): a meeting that had not started
at ``as_of`` gives no edge.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import False_, or_, select

from specivo.conversations import api as conversations
from specivo.models.meeting import Meeting, MeetingLink
from specivo.models.passage_link import PassageLink
from specivo.models.project import Project
from specivo.services.entity_link_model import NodeKey, _RawEdge
from specivo.services.entity_link_types import ISSUE, MEETING, WIKI_PAGE, meeting_ref

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.core.time_window import TimeWindow
    from specivo.services.entity_link_decisions import DecisionEdges

KIND_DISCUSSED_IN = "discussed_in"
KIND_HELD_FOR = "held_for"
#: The meeting edges between items (``ITEM_KINDS`` of the link graph), and the one to a hub.
MEETING_ITEM_KINDS = frozenset({KIND_DISCUSSED_IN})
MEETING_HUB_KINDS = frozenset({KIND_HELD_FOR})
MEETING_KINDS = MEETING_ITEM_KINDS | MEETING_HUB_KINDS

#: The first part of each row's raw identity, which ``link_provenance`` turns into the edge id.
IDENTITY_MEETING_LINK = "meeting_link"
IDENTITY_PASSAGE_LINK = "passage_link"
IDENTITY_HELD_FOR = "held_for"

#: A quote on a graph edge is cut to this many code points over all its parts.
GRAPH_QUOTE_MAX_CHARS = 300

_NODE_VERSION = "version"
_NODE_SPRINT = "sprint"


@dataclass(frozen=True, slots=True)
class _Frontier:
    """What one read starts from: issues, pages and meetings (any direction), meetings read out of."""

    issues: set[int] = field(default_factory=set)
    pages: set[int] = field(default_factory=set)
    meetings: set[int] = field(default_factory=set)
    out: set[int] = field(default_factory=set)

    @classmethod
    def of(cls, nodes: Iterable[NodeKey], direction: str) -> _Frontier:
        by_type: dict[str, set[int]] = {ISSUE: set(), WIKI_PAGE: set(), MEETING: set()}
        for node_type, node_id in nodes:
            if node_type in by_type:
                by_type[node_type].add(node_id)
        meetings = by_type[MEETING]
        return cls(by_type[ISSUE], by_type[WIKI_PAGE], meetings, meetings if direction in ("out", "both") else set())

    def reads(self, kind: str) -> bool:
        if kind == KIND_HELD_FOR:
            return bool(self.out)
        return bool(self.issues or self.pages or self.meetings)


_Read = Callable[["_Frontier", "TimeWindow", int], Awaitable[tuple[list[_RawEdge], bool]]]


class MeetingEdges:
    """The meeting edges one reader may see, read in batches; the meeting half of ``GraphReader``.

    The item checks (issues, live pages) and the window come from the
    reader's ``DecisionEdges`` and ``HubReader``; the meetings' read rule is
    computed once per read.
    """

    def __init__(self, decisions: DecisionEdges) -> None:
        self.decisions = decisions
        self.hubs = decisions.hubs
        self._clause: ColumnElement[bool] | None = None
        # The decisions' ``decided_in`` to a meeting uses this reader's rule, computed once for both.
        decisions.meeting_edges = self

    async def meeting_clause(self) -> ColumnElement[bool]:
        """The meetings the reader may open, as a predicate over ``meetings`` (computed once)."""
        if self._clause is None:
            from specivo.services.meeting_visibility import visible_meetings_clause

            self._clause = await visible_meetings_clause(self.hubs.session, self.hubs.user)
        return self._clause

    async def visible_meeting(self, meeting_id: Any) -> ColumnElement[bool]:
        """*meeting_id* (a column) names a meeting the reader may open."""
        clause: ColumnElement[bool] = meeting_id.in_(select(Meeting.id).where(await self.meeting_clause()))
        return clause

    async def edges(
        self, nodes: Iterable[NodeKey], direction: str, kinds: frozenset[str], limit: int
    ) -> tuple[list[_RawEdge], bool]:
        """The meeting edges of the issues, pages and meetings among *nodes*; whether a query reached *limit*.

        One query per table (meeting links, passage links, the meetings' own
        rows), each holding at most *limit* rows the reader may see.
        """
        ends = _Frontier.of(nodes, direction)
        reads: list[_Read] = []
        if KIND_DISCUSSED_IN in kinds and ends.reads(KIND_DISCUSSED_IN):
            reads += [self._meeting_links, self._passage_links]
        if KIND_HELD_FOR in kinds and ends.reads(KIND_HELD_FOR):
            reads.append(self._held_for)
        edges: list[_RawEdge] = []
        hit = False
        # A reader who may open no meeting at all (module off, no permission) costs no statement.
        if reads and isinstance(await self.meeting_clause(), False_):
            return [], False
        for read in reads:
            found, capped = await read(ends, self.hubs.window, limit)
            edges.extend(found)
            hit = hit or capped
        return await cite_excerpts(self.hubs.session, edges), hit

    def _ends_of(self, ends: _Frontier, issue_id: Any, page_id: Any, meeting_id: Any) -> ColumnElement[bool]:
        """Rows of the frontier: their issue, page or meeting is one of its nodes."""
        return or_(issue_id.in_(ends.issues), page_id.in_(ends.pages), meeting_id.in_(ends.meetings))

    async def _meeting_links(self, ends: _Frontier, window: TimeWindow, limit: int) -> tuple[list[_RawEdge], bool]:
        link = MeetingLink
        stmt = (
            select(link.id, link.meeting_id, link.target_issue_id, link.target_wiki_page_id, Meeting.starts_at)
            .join(Meeting, Meeting.id == link.meeting_id)
            .where(
                self._ends_of(ends, link.target_issue_id, link.target_wiki_page_id, link.meeting_id),
                await self.meeting_clause(),
                await self.decisions.item_clause(link.target_issue_id, link.target_wiki_page_id),
                window.clause(Meeting.starts_at),
            )
            .order_by(link.id)
            .limit(limit)
        )
        rows = (await self.hubs.session.execute(stmt)).all()
        edges = [
            _RawEdge(
                item_node(issue_id, page_id),
                (MEETING, meeting_id),
                KIND_DISCUSSED_IN,
                identity=(IDENTITY_MEETING_LINK, link_id),
                at=starts_at,
            )
            for link_id, meeting_id, issue_id, page_id, starts_at in rows
        ]
        return edges, len(rows) >= limit

    async def _passage_links(self, ends: _Frontier, window: TimeWindow, limit: int) -> tuple[list[_RawEdge], bool]:
        link = PassageLink
        stmt = (
            select(
                link.id,
                Meeting.id,
                link.target_issue_id,
                link.target_wiki_page_id,
                link.link_type,
                link.excerpt_id,
                Meeting.starts_at,
            )
            .join(Meeting, Meeting.conversation_id == link.conversation_id)
            .where(
                self._ends_of(ends, link.target_issue_id, link.target_wiki_page_id, Meeting.id),
                link.rejected_at.is_(None),
                await self.meeting_clause(),
                await self.decisions.item_clause(link.target_issue_id, link.target_wiki_page_id),
                window.clause(Meeting.starts_at),
            )
            .order_by(link.id)
            .limit(limit)
        )
        rows = (await self.hubs.session.execute(stmt)).all()
        edges = [
            _RawEdge(
                item_node(issue_id, page_id),
                (MEETING, meeting_id),
                KIND_DISCUSSED_IN,
                label=link_type,
                identity=(IDENTITY_PASSAGE_LINK, link_id),
                at=starts_at,
                excerpt_id=excerpt_id,
            )
            for link_id, meeting_id, issue_id, page_id, link_type, excerpt_id, starts_at in rows
        ]
        return edges, len(rows) >= limit

    async def _held_for(self, ends: _Frontier, window: TimeWindow, limit: int) -> tuple[list[_RawEdge], bool]:
        stmt = (
            select(Meeting.id, Meeting.fixed_version_id, Meeting.sprint_id, Meeting.starts_at)
            .where(
                Meeting.id.in_(ends.out),
                or_(Meeting.fixed_version_id.is_not(None), Meeting.sprint_id.is_not(None)),
                await self.meeting_clause(),
                window.clause(Meeting.starts_at),
            )
            .order_by(Meeting.id)
            .limit(limit)
        )
        rows = (await self.hubs.session.execute(stmt)).all()
        edges: list[_RawEdge] = []
        for meeting_id, version_id, sprint_id, starts_at in rows:
            for hub_type, hub_id in ((_NODE_VERSION, version_id), (_NODE_SPRINT, sprint_id)):
                if hub_id is not None:
                    edges.append(
                        _RawEdge(
                            (MEETING, meeting_id),
                            (hub_type, hub_id),
                            KIND_HELD_FOR,
                            identity=(IDENTITY_HELD_FOR, meeting_id, hub_type),
                            at=starts_at,
                        )
                    )
        return edges, len(rows) >= limit


def item_node(issue_id: int | None, page_id: int | None) -> NodeKey:
    """The node a link's target columns name."""
    return (ISSUE, issue_id) if issue_id is not None else (WIKI_PAGE, page_id)


async def frontier_meeting_edges(
    meetings: MeetingEdges, nodes: Iterable[NodeKey], direction: str, kinds: frozenset[str], cap: int
) -> list[_RawEdge]:
    """The meeting edges of a walk's frontier; a capped read marks the walk truncated (``HubReader.capped``)."""
    if not kinds & MEETING_KINDS:
        return []
    edges, hit = await meetings.edges(nodes, direction, kinds, cap)
    meetings.hubs.capped = meetings.hubs.capped or hit
    return edges


# ---------------------------------------------------------------------------
# Citations
# ---------------------------------------------------------------------------


def parts_label(quote: conversations.ExcerptQuote) -> str:
    """``p34-p36, p40``: the passages each part of a quote runs over, in time order."""
    labels = []
    for part in quote.parts:
        last = part.end_number
        labels.append(f"p{part.number}" if last is None or last == part.number else f"p{part.number}-p{last}")
    return ", ".join(labels)


async def cite_excerpts(session: AsyncSession, edges: Sequence[_RawEdge]) -> list[_RawEdge]:
    """*edges* with the citation of each one that names an excerpt (``excerpt_id``) filled in.

    The caller has read the edges for the reader: their meetings are ones the
    reader may open. Two queries for all of them (the meetings' refs, the
    excerpts' words); an edge whose excerpt has no words left is dropped, as a
    quote of it would show nothing.
    """
    excerpts = {edge.excerpt_id for edge in edges} - {None}
    if not excerpts:
        return list(edges)
    refs = await _meeting_refs(session, {_meeting_of(edge) for edge in edges})
    quotes = await conversations.excerpt_quotes(
        session, {int(e) for e in excerpts if e is not None}, conversations.KIND_MEETING, GRAPH_QUOTE_MAX_CHARS
    )

    def cited(edge: _RawEdge) -> bool:
        home = refs.get(_meeting_of(edge))
        return home is not None and cite(
            edge, quotes.get(edge.excerpt_id or 0), lambda number: meeting_ref(home[0], home[1], number)
        )

    return [edge for edge in edges if edge.excerpt_id is None or cited(edge)]


def cite(edge: _RawEdge, quote: conversations.ExcerptQuote | None, ref_of: Callable[[int], str]) -> bool:
    """Fill *edge*'s citation from *quote*, *ref_of* a passage number; False when there is nothing to cite."""
    from specivo.services.passage_link_reads import quote_text

    if quote is None or not quote.parts or not quote.parts[0].passages:
        return False
    edge.anchor = ref_of(quote.parts[0].passages[0].number)
    edge.excerpt = parts_label(quote)
    edge.quote = quote_text(quote) + (" …" if quote.truncated else "")
    edge.imported = any(p.imported for part in quote.parts for p in part.passages)
    return True


def _meeting_of(edge: _RawEdge) -> int:
    """The meeting an excerpt-citing edge points at (its target)."""
    return int(edge.target[1]) if edge.target is not None and edge.target[0] == MEETING else 0


async def _meeting_refs(session: AsyncSession, ids: set[int]) -> dict[int, tuple[str, int]]:
    """``meeting id -> (project key, number)``; one query."""
    ids.discard(0)
    if not ids:
        return {}
    rows = await session.execute(
        select(Meeting.id, Project.key, Meeting.number)
        .join(Project, Project.id == Meeting.project_id)
        .where(Meeting.id.in_(sorted(ids)))
    )
    return {meeting_id: (key, number) for meeting_id, key, number in rows.all()}
