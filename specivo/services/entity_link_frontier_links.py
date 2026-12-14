"""The ranked neighbour families of a frontier: text links out and in, and relations, one statement each.

Each read takes every issue (or every page) of the frontier at once and keeps,
per node, exactly what a read of that node alone kept
(``entity_link_frontier_ranks.ranked_per_node``): the reader's checks in SQL
before the cap (:class:`NeighbourCap`), the first ``limit`` distinct far ends,
at most ``per_neighbour`` edges to each. The results are by node id, each in
row id order, as the edges of that node.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import any_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from specivo.models.entity_link import EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.relation import IssueRelation
from specivo.models.wiki import WikiPage
from specivo.services.entity_link_frontier_ranks import ranked_per_node
from specivo.services.entity_link_kinds import KIND_RELATION
from specivo.services.entity_link_model import NodeKey, _RawEdge
from specivo.services.entity_link_neighbour_cap import NeighbourCap
from specivo.services.entity_link_neighbours import (
    link_label,
    link_source,
    out_edge,
    source_columns,
    source_key,
    target_key,
)
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE

#: The id column that types the node ids of each item type.
ID_COLUMN = {ISSUE: Issue.id, WIKI_PAGE: WikiPage.id}


async def text_out_of(
    session: AsyncSession, node_type: str, ids: Sequence[int], kinds: frozenset[str], cap: NeighbourCap
) -> dict[int, list[_RawEdge]]:
    """The text links written in each issue (or page) of *ids*, its own text and its comments, of *kinds*."""
    # An alias, so the comment ids never correlate with the comment joined below.
    comment: Any = aliased(Journal)
    own_column = EntityLink.source_issue_id if node_type == ISSUE else EntityLink.source_wiki_page_id
    parent_column = comment.issue_id if node_type == ISSUE else comment.wiki_page_id
    note_ok, target_ok, own_reading = cap.note_ok(), await cap.target_ok(), await cap.own_reading()

    def visible(node: Any) -> Any:
        journals = select(comment.id).where(parent_column == node).correlate_except(comment)
        # ``= ANY(ARRAY(...))``: an index condition, so the two sources are read through their indexes.
        in_comments = EntityLink.source_journal_id == any_(func.array(journals.scalar_subquery()))
        return (
            select(EntityLink.id)
            .outerjoin(Journal, Journal.id == EntityLink.source_journal_id)
            .where(
                or_(own_column == node, in_comments),
                EntityLink.kind.in_(kinds),
                note_ok,
                target_ok,
                own_reading,
                cap.window.clause(EntityLink.created_at),
            )
        )

    # The link's real source comes back with it: a row whose source is not the node (a subquery that
    # stopped correlating to it) is dropped rather than drawn from the wrong item.
    stmt = select(EntityLink, Journal.issue_id, Journal.wiki_page_id).outerjoin(
        Journal, Journal.id == EntityLink.source_journal_id
    )
    rows = await ranked_per_node(
        session, cap, ID_COLUMN[node_type], ids, visible, EntityLink.id, lambda _node: target_key(), stmt
    )
    edges: dict[int, list[_RawEdge]] = {}
    for node_id, found in rows.items():
        node: NodeKey = (node_type, node_id)
        edges[node_id] = [
            out_edge(node, link)
            for link, journal_issue_id, journal_page_id in found
            if link_source(link, journal_issue_id, journal_page_id) == node
        ]
    return edges


async def text_in_of(
    session: AsyncSession, node_type: str, ids: Sequence[int], kinds: frozenset[str], cap: NeighbourCap
) -> dict[int, list[_RawEdge]]:
    """The text links that point at each issue (or page) of *ids*, each from the item whose text holds it."""
    column = EntityLink.target_issue_id if node_type == ISSUE else EntityLink.target_wiki_page_id
    source_issue, source_page = source_columns()
    own = source_issue if node_type == ISSUE else source_page
    source_ok = or_(
        source_issue.is_not(None) & await cap.issue_ok(source_issue),
        source_page.is_not(None) & await cap.page_ok(source_page),
    )
    note_ok, own_reading = cap.note_ok(), await cap.own_reading()

    def visible(node: Any) -> Any:
        return (
            select(EntityLink.id)
            .outerjoin(Journal, Journal.id == EntityLink.source_journal_id)
            .where(column == node, EntityLink.kind.in_(kinds), source_ok, func.coalesce(own, 0) != node)
            .where(note_ok, own_reading, cap.window.clause(EntityLink.created_at))
        )

    stmt = select(EntityLink, Journal.issue_id, Journal.wiki_page_id).outerjoin(
        Journal, Journal.id == EntityLink.source_journal_id
    )
    rows = await ranked_per_node(
        session, cap, ID_COLUMN[node_type], ids, visible, EntityLink.id, lambda _node: source_key(), stmt
    )
    edges: dict[int, list[_RawEdge]] = {}
    for node_id, found in rows.items():
        node: NodeKey = (node_type, node_id)
        edges[node_id] = []
        for link, journal_issue_id, journal_page_id in found:
            source = link_source(link, journal_issue_id, journal_page_id)
            if source is None or source == node:
                continue
            edges[node_id].append(
                _RawEdge(
                    source,
                    node,
                    link.kind,
                    label=link_label(link),
                    via_journal_id=link.source_journal_id,
                    identity=("text", link.id),
                    unless_wiki_of=link.prefix_project_id,
                )
            )
    return edges


def _other_end(node: Any) -> Any:
    """The issue at the other end of a relation of *node*: the far end its edges share."""
    return case((IssueRelation.issue_from_id == node, IssueRelation.issue_to_id), else_=IssueRelation.issue_from_id)


async def relations_of(session: AsyncSession, ids: Sequence[int], cap: NeighbourCap) -> dict[int, list[_RawEdge]]:
    """Each issue's relations, labelled as seen from it, the other issue one the reader may see."""
    from specivo.services.relation_service import RELATION_TYPES

    to_ok, from_ok = await cap.issue_ok(IssueRelation.issue_to_id), await cap.issue_ok(IssueRelation.issue_from_id)

    def visible(node: Any) -> Any:
        return select(IssueRelation.id).where(
            or_((IssueRelation.issue_from_id == node) & to_ok, (IssueRelation.issue_to_id == node) & from_ok),
            cap.window.clause(IssueRelation.created_at),
        )

    rows = await ranked_per_node(
        session, cap, Issue.id, ids, visible, IssueRelation.id, _other_end, select(IssueRelation)
    )
    edges: dict[int, list[_RawEdge]] = {}
    for node_id, found in rows.items():
        node: NodeKey = (ISSUE, node_id)
        edges[node_id] = []
        for (rel,) in found:
            label: str | None
            if rel.issue_from_id == node_id:
                other, label = rel.issue_to_id, rel.relation_type
            else:
                other, label = rel.issue_from_id, RELATION_TYPES[rel.relation_type]["sym"]
            edges[node_id].append(
                _RawEdge(node, (ISSUE, other), KIND_RELATION, relation_type=label, identity=(KIND_RELATION, rel.id))
            )
    return edges


async def relations_into(session: AsyncSession, ids: Sequence[int], cap: NeighbourCap) -> dict[int, list[_RawEdge]]:
    """The relations that point at each issue: stored towards it, or symmetric; each drawn from the other issue."""
    from specivo.services.relation_service import RELATION_TYPES

    symmetric = [name for name, info in RELATION_TYPES.items() if info["sym"] == name]
    to_ok, from_ok = await cap.issue_ok(IssueRelation.issue_to_id), await cap.issue_ok(IssueRelation.issue_from_id)

    def visible(node: Any) -> Any:
        towards = IssueRelation.issue_to_id == node
        both_ways = (IssueRelation.issue_from_id == node) & IssueRelation.relation_type.in_(symmetric)
        return select(IssueRelation.id).where(
            or_(towards & from_ok, both_ways & to_ok), cap.window.clause(IssueRelation.created_at)
        )

    rows = await ranked_per_node(
        session, cap, Issue.id, ids, visible, IssueRelation.id, _other_end, select(IssueRelation)
    )
    edges: dict[int, list[_RawEdge]] = {}
    for node_id, found in rows.items():
        node: NodeKey = (ISSUE, node_id)
        edges[node_id] = []
        for (rel,) in found:
            other = rel.issue_from_id if rel.issue_to_id == node_id else rel.issue_to_id
            edges[node_id].append(
                _RawEdge(
                    (ISSUE, other),
                    node,
                    KIND_RELATION,
                    relation_type=rel.relation_type,
                    identity=(KIND_RELATION, rel.id),
                )
            )
    return edges
