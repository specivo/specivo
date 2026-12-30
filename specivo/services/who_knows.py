"""Who knows about an issue, a wiki page or a topic: people ranked by their edges to the items around it.

The items are a *neighbourhood*: for a ``ref``, the item and its best-ranked
neighbours from the context pack (``context_pack.ranked_neighbourhood``: links,
relations, decisions, meetings that discussed it and parent/child, two hops
over the strongest kinds); for a ``query``, the top issue and wiki hits of the
project's search (hybrid: keyword alone when no embedding model is
configured). A meeting is in the neighbourhood only for a reader who may open
it, and its speakers (``spoke_in``) count only then, with the meeting as
their evidence; a chat and who wrote in it (``wrote_in``) likewise.
:func:`rank_people` takes the neighbourhood as an argument, so any caller can
supply its own.

Each person scores the weights of their edges to those items
(:data:`WEIGHTS`): the assignee always counts (unless left out), the people
edges only as the project switched them on (``graph_people_edges``,
``entity_link_people``); with none switched on and the assignee left out the
answer is 422 ``people_edges_off``. Every edge goes through the reader's
filter first, so a hidden item, a private note or time entries the reader may
not read never lift a person's score, and the anonymous reader gets no people.
Ties go to the person with more contributions, then by login.

An edge read is bounded (:data:`EDGE_ROW_CAP` people per item and kind):
when an item had more, the answer says ``truncated`` and the ranking is
over the people read. A person's ``active`` is null for a reader who may not
list every user (``entity_link_people.shows_status``).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError, NotFoundError, ValidationError
from specivo.core.time_window import TimeWindow
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.entity_link_model import LinkNode, NodeKey, _RawEdge, ids_of
from specivo.services.entity_link_nodes import KIND_ASSIGNED_TO, NODE_USER, hub_edges_of
from specivo.services.entity_link_people import (
    KIND_AUTHORED,
    KIND_COMMENTED,
    KIND_EDITED,
    KIND_LOGGED_TIME,
    people_edge_kinds,
    shows_people,
)
from specivo.services.entity_link_speakers import KIND_SPOKE_IN
from specivo.services.entity_link_types import (
    CONVERSATION,
    ISSUE,
    MEETING,
    WIKI_PAGE,
    item_type,
    item_type_of_search_hit,
)
from specivo.services.entity_link_writers import KIND_WROTE_IN

#: How much one edge from a person to an item counts.
WEIGHTS: dict[str, int] = {
    KIND_ASSIGNED_TO: 3,
    KIND_AUTHORED: 2,
    KIND_EDITED: 2,
    KIND_SPOKE_IN: 2,
    KIND_WROTE_IN: 2,
    KIND_COMMENTED: 1,
    KIND_LOGGED_TIME: 1,
}
#: Neighbours of a ``ref`` used at most, and search hits of a ``query`` used at most.
NEIGHBOURHOOD_LIMIT = 20
QUERY_HITS = 20
#: People returned at most.
WHO_KNOWS_MAX_LIMIT = 20
CODE_PEOPLE_EDGES_OFF = "people_edges_off"
#: Rows per edge query (people per item and kind): generous for ~20 items, but bounded.
EDGE_ROW_CAP = 2000


@dataclass(slots=True)
class Expert:
    """One person and why they rank: their score and, per item, the kinds of their edges to it."""

    user: LinkNode
    score: int = 0
    contributions: int = 0
    evidence: dict[NodeKey, set[str]] = field(default_factory=lambda: defaultdict(set))


@dataclass(slots=True)
class WhoKnows:
    project: str
    ref: str | None
    query: str | None
    kinds: list[str]
    items: int
    people: list[dict[str, Any]]
    truncated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "ref": self.ref,
            "query": self.query,
            "kinds": self.kinds,
            "items": self.items,
            "truncated": self.truncated,
            "people": self.people,
        }


@dataclass(slots=True)
class RankedPeople:
    """What :func:`rank_people` found: the people, best first, and whether an edge read was capped."""

    people: list[dict[str, Any]]
    truncated: bool = False


def counted_kinds(project: Project, *, include_assignee: bool) -> frozenset[str]:
    """The edge kinds that count in *project*; 422 ``people_edges_off`` when that leaves none."""
    kinds = people_edge_kinds(project.settings) | ({KIND_ASSIGNED_TO} if include_assignee else frozenset())
    if not kinds:
        raise AppError(
            code=CODE_PEOPLE_EDGES_OFF,
            message=(
                f"Project {project.key} shows no people edges (graph_people_edges); "
                "only the assignee could count, and include_assignee is false"
            ),
            status_code=422,
        )
    return kinds


async def who_knows(
    session: AsyncSession,
    user: User,
    project: Project,
    *,
    ref: str | None = None,
    query: str | None = None,
    limit: int = 5,
    include_assignee: bool = True,
) -> WhoKnows:
    """Who knows about *ref* (an issue or page of *project*) or *query* (a topic searched in *project*).

    The caller has already checked that *user* may reach *project*; a project
    whose issues and wiki the user may not read is not found either. A *ref*
    the user may not see is not found, exactly like a missing one.
    """
    await require_graph_readable(session, user, project)
    ref = (ref or "").strip() or None
    query = (query or "").strip() or None
    if (ref is None) == (query is None):
        raise ValidationError("Give either ref or q (query), not both", field="ref")
    kinds = counted_kinds(project, include_assignee=include_assignee)
    limit = max(1, min(limit, WHO_KNOWS_MAX_LIMIT))
    if ref is not None:
        items = await ref_neighbourhood(session, user, project, ref)
    else:
        items = await query_items(session, user, project, query or "")
    ranked = await rank_people(session, user, items, kinds, limit)
    return WhoKnows(project.key, ref, query, sorted(kinds), len(items), ranked.people, ranked.truncated)


async def require_graph_readable(session: AsyncSession, user: User, project: Project) -> None:
    """404 unless *user* may read *project*'s issues or wiki (the items who-knows ranks people by)."""
    from specivo.services.entity_link_nodes import HubReader

    hubs = HubReader(session, user)
    if not (await hubs.issues_readable(project.id) or await hubs.wiki_readable(project.id)):
        raise NotFoundError(f"Project '{project.key}' not found")


async def ref_neighbourhood(session: AsyncSession, user: User, project: Project, ref: str) -> list[NodeKey]:
    """*ref* and the best linked issues and pages around it that *user* may see: the context pack's neighbourhood.

    Ranked by ``context_pack`` (kind, provenance, recency, hop; one hop over
    any link, two over typed links, decisions and parent/child), at most
    :data:`NEIGHBOURHOOD_LIMIT` items besides *ref*.
    """
    from specivo.services.context_pack import ranked_neighbourhood
    from specivo.services.entity_link_service import resolve_root

    root = await resolve_root(session, user, ref)
    described = await item_type(root[0]).describe(session, {root[1]})
    if root[0] not in (ISSUE, WIKI_PAGE) or root not in described or described[root].project != project.key:
        raise ValidationError(f"{ref} is not an issue or wiki page of project {project.key}", field="ref")
    return await ranked_neighbourhood(session, user, root, limit=NEIGHBOURHOOD_LIMIT)


async def query_items(session: AsyncSession, user: User, project: Project, query: str) -> list[NodeKey]:
    """The top issue and wiki-page hits of *query* in *project* that *user* may see, best first."""
    from specivo.services.search_service import SearchService

    hits, _total, _counts = await SearchService().hybrid_search(
        session, query, user=user, project_id=project.id, limit=QUERY_HITS
    )
    items: list[NodeKey] = []
    for hit in hits:
        node_type = item_type_of_search_hit(hit.result_type)
        if node_type in (ISSUE, WIKI_PAGE) and (node_type, hit.id) not in items:
            items.append((node_type, hit.id))
    return items


async def rank_people(
    session: AsyncSession,
    user: User,
    items: Sequence[NodeKey],
    kinds: frozenset[str],
    limit: int,
    *,
    window: TimeWindow | None = None,
) -> RankedPeople:
    """The *limit* people with the highest score over *items* (a neighbourhood), each with their evidence.

    With *window* only the edges inside it count, as in a graph read with it
    (``entity_link_time``): ``as_of`` a time, the contributions made by then
    and an assignee set by then.
    """
    from specivo.services.entity_link_reader import GraphReader

    if not items or not shows_people(user):
        return RankedPeople([])
    reader = GraphReader(session, user)
    clock = reader.hubs.set_window(window if window is not None and window.active else None)
    raw, truncated = await _edges(reader, items, kinds)
    edges = await reader.filter(raw)
    if clock is not None:
        edges = await clock.keep(edges)
    people = {edge.target for edge in edges if edge.target is not None and reader.hubs.visible(edge.target)}
    if not people:
        return RankedPeople([], truncated)
    described = await reader.hubs.people.describe({person[1] for person in people})
    statuses = await reader.hubs.people.statuses_visible()
    experts = _tally(edges, described)
    ranked = sorted(experts, key=lambda e: (-e.score, -e.contributions, e.user.ref))[:limit]
    refs = await _item_refs(session, {item for expert in ranked for item in expert.evidence})
    return RankedPeople([_expert_dict(expert, items, refs, statuses=statuses) for expert in ranked], truncated)


async def _edges(reader: Any, items: Sequence[NodeKey], kinds: frozenset[str]) -> tuple[list[_RawEdge], bool]:
    """The assignee and people edges of *items*, before the reader's filter, and whether a read was capped."""
    issues = ids_of(items, ISSUE)
    edges: list[_RawEdge] = []
    hit = False
    if KIND_ASSIGNED_TO in kinds and issues:
        assignees, hit = await hub_edges_of(reader.hubs, issues, set(), frozenset({KIND_ASSIGNED_TO}), EDGE_ROW_CAP)
        edges.extend(assignees)
    people, people_hit = await reader.hubs.people.item_edges(items, kinds, EDGE_ROW_CAP)
    edges.extend(people)
    return [edge for edge in edges if edge.target is not None and edge.target[0] == NODE_USER], hit or people_hit


def _tally(edges: Sequence[_RawEdge], people: dict[NodeKey, LinkNode]) -> list[Expert]:
    """Each person's score, contributions and evidence over *edges* (filtered for the reader already)."""
    experts: dict[NodeKey, Expert] = {}
    for edge in edges:
        if edge.target not in people or edge.source is None:
            continue
        expert = experts.setdefault(edge.target, Expert(people[edge.target]))
        expert.score += WEIGHTS.get(edge.kind, 0)
        expert.contributions += int(edge.label) if edge.label and edge.label.isdecimal() else 1
        expert.evidence[edge.source].add(edge.kind)
    return list(experts.values())


async def _item_refs(session: AsyncSession, nodes: set[NodeKey]) -> dict[NodeKey, str]:
    refs: dict[NodeKey, str] = {}
    for node_type in (ISSUE, WIKI_PAGE, MEETING, CONVERSATION):
        ids = {node[1] for node in nodes if node[0] == node_type}
        if ids:
            refs.update({key: node.ref for key, node in (await item_type(node_type).describe(session, ids)).items()})
    return refs


def _expert_dict(
    expert: Expert, items: Sequence[NodeKey], refs: dict[NodeKey, str], *, statuses: bool
) -> dict[str, Any]:
    from specivo.services.entity_link_people import INACTIVE

    node = expert.user
    evidence = [
        {"ref": refs[item], "kinds": sorted(expert.evidence[item], key=lambda k: (-WEIGHTS.get(k, 0), k))}
        for item in items
        if item in expert.evidence and item in refs
    ]
    return {
        "user": node.ref,
        "login": node.ref.removeprefix(f"{NODE_USER}:"),
        "name": node.title,
        "active": node.status != INACTIVE if statuses else None,
        "score": expert.score,
        "evidence": evidence,
    }
