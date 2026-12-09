"""The capped item-edge reads of a path search: text links, relations and parent/child edges of a frontier.

Used by ``entity_link_query.find_path``: each read is one query for the whole
frontier with at most ``RowCap.limit`` rows, and keeps in SQL, before that
limit, only rows the reader may see (see :func:`item_edges`), so content the
reader cannot see never spends the cap.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from specivo.core.time_window import TimeWindow
from specivo.models.entity_link import TARGET_ISSUE, TARGET_WIKI_PAGE, EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.relation import IssueRelation
from specivo.models.wiki import WikiPage
from specivo.services.entity_link_decisions import DecisionEdges
from specivo.services.entity_link_model import NodeKey, _RawEdge
from specivo.services.entity_link_service import (
    KIND_CHILD,
    KIND_PARENT,
    KIND_RELATION,
    STORED_LINK_KINDS,
    _hierarchy_edge,
    _target_node,
    link_label,
)
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE


@dataclass(slots=True)
class RowCap:
    """At most ``limit`` rows per query; ``hit`` records that a query reached it (something was left out).

    Every query keeps only rows whose ends the reader may see, before the
    limit: ``items`` (the reader's ``DecisionEdges``) gives the issue, page
    and comment checks as SQL, so a hidden source or target takes no place
    under the cap, exactly like one that does not exist.
    """

    limit: int
    items: DecisionEdges
    hit: bool = False
    # For text links: the reader's ``own_reading_clause``, applied before the limit.
    own_reading: Any = None
    # The read's time window: text links and relations made inside it, items that existed at its ``as_of``.
    window: TimeWindow = field(default_factory=TimeWindow)

    def check(self, rows: Sequence[Any]) -> Sequence[Any]:
        self.hit = self.hit or len(rows) >= self.limit
        return rows


async def item_edges(
    session: AsyncSession, issues: set[int], pages: set[int], kinds: frozenset[str], cap: RowCap
) -> list[_RawEdge]:
    """Text links, relations and parent/child edges of many issues and pages at once, in either direction.

    One query per edge family, each with at most ``cap.limit`` rows, and each
    keeping in SQL, before the limit, only rows the reader's own filter would
    keep (``_Reader.filter`` checks them again): both ends issues or live
    pages the reader may see (``cap.items``), a text link's comment one they
    may read, and not the own-wiki reading of a ``[[KEY:Page]]`` link they see
    as a link into KEY (``cap.own_reading``). A target is judged where it is
    now, so a link written with a moved issue's old key counts for the
    readers of its current project. Links to missing targets and to
    attachments are left out in the query too: a path cannot run through
    them, and neither a link to a missing issue nor one to an issue the
    reader may not see takes any place under the cap: the two look alike.
    """
    edges: list[_RawEdge] = []
    if kinds & STORED_LINK_KINDS and (issues or pages):
        edges.extend(await _text_edges(session, issues, pages, kinds & STORED_LINK_KINDS, cap))
    if issues and KIND_RELATION in kinds:
        edges.extend(await _relations_of(session, issues, cap))
    if kinds & {KIND_PARENT, KIND_CHILD}:
        from_child = KIND_PARENT in kinds
        edges.extend(await _hierarchy_of(session, ISSUE, issues, cap, from_child=from_child))
        edges.extend(await _hierarchy_of(session, WIKI_PAGE, pages, cap, from_child=from_child))
    return edges


async def _relations_of(session: AsyncSession, issues: set[int], cap: RowCap) -> list[_RawEdge]:
    stmt = (
        select(IssueRelation)
        .where(
            or_(IssueRelation.issue_from_id.in_(issues), IssueRelation.issue_to_id.in_(issues)),
            await cap.items.issue_clause(IssueRelation.issue_from_id),
            await cap.items.issue_clause(IssueRelation.issue_to_id),
            cap.window.clause(IssueRelation.created_at),
        )
        .order_by(IssueRelation.id)
        .limit(cap.limit)
    )
    rows = cap.check((await session.execute(stmt)).scalars().all())
    return [
        _RawEdge(
            (ISSUE, rel.issue_from_id),
            (ISSUE, rel.issue_to_id),
            KIND_RELATION,
            relation_type=rel.relation_type,
            identity=(KIND_RELATION, rel.id),
        )
        for rel in rows
    ]


async def _hierarchy_of(
    session: AsyncSession, node_type: str, ids: set[int], cap: RowCap, *, from_child: bool
) -> list[_RawEdge]:
    """The parent and the children of each issue (or each page) in *ids*, both ends visible to the reader."""
    if not ids:
        return []
    # An alias: the visibility subqueries read the unaliased table, which must not correlate with this row.
    child: Any = aliased(Issue if node_type == ISSUE else WikiPage)
    visible = cap.items.issue_clause if node_type == ISSUE else cap.items.page_clause
    stmt = (
        select(child.id, child.parent_id)
        .where(
            or_(child.id.in_(ids) & child.parent_id.is_not(None), child.parent_id.in_(ids)),
            await visible(child.id),
            await visible(child.parent_id),
            cap.window.created_clause(child.created_at),
        )
        .order_by(child.id)
        .limit(cap.limit)
    )
    rows = cap.check((await session.execute(stmt)).all())
    return [
        _hierarchy_edge(node_type, child_id, parent_id, from_child=from_child)
        for child_id, parent_id in rows
        if parent_id is not None
    ]


async def _text_edges(
    session: AsyncSession, issues: set[int], pages: set[int], kinds: frozenset[str], cap: RowCap
) -> list[_RawEdge]:
    conditions = []
    if issues:
        conditions += [
            EntityLink.source_issue_id.in_(issues),
            Journal.issue_id.in_(issues),
            EntityLink.target_issue_id.in_(issues),
        ]
    if pages:
        conditions += [
            EntityLink.source_wiki_page_id.in_(pages),
            Journal.wiki_page_id.in_(pages),
            EntityLink.target_wiki_page_id.in_(pages),
        ]
    # The source: the issue or page whose text, or whose comment, holds the link.
    source_issue = func.coalesce(EntityLink.source_issue_id, Journal.issue_id)
    source_page = func.coalesce(EntityLink.source_wiki_page_id, Journal.wiki_page_id)
    stmt = (
        select(EntityLink, Journal.issue_id, Journal.wiki_page_id)
        .outerjoin(Journal, Journal.id == EntityLink.source_journal_id)
        .where(
            EntityLink.kind.in_(kinds),
            or_(*conditions),
            EntityLink.target_type.in_((TARGET_ISSUE, TARGET_WIKI_PAGE)),
            await cap.items.item_clause(source_issue, source_page),
            cap.items.note_clause(Journal),
            await cap.items.item_clause(EntityLink.target_issue_id, EntityLink.target_wiki_page_id),
            true() if cap.own_reading is None else cap.own_reading,
            cap.window.clause(EntityLink.created_at),
        )
        .order_by(EntityLink.id)
        .limit(cap.limit)
    )
    rows = cap.check((await session.execute(stmt)).all())
    edges: list[_RawEdge] = []
    for link, journal_issue_id, journal_page_id in rows:
        source = _link_source(link, journal_issue_id, journal_page_id)
        target = _target_node(link)
        if source is None or target is None or target[0] not in (ISSUE, WIKI_PAGE) or source == target:
            continue
        edges.append(
            _RawEdge(
                source,
                target,
                link.kind,
                label=link_label(link),
                via_journal_id=link.source_journal_id,
                identity=("text", link.id),
                unless_wiki_of=link.prefix_project_id,
            )
        )
    return edges


def _link_source(link: EntityLink, journal_issue_id: int | None, journal_page_id: int | None) -> NodeKey | None:
    """The issue or page whose text (or comment) holds *link*."""
    if link.source_issue_id is not None:
        return (ISSUE, link.source_issue_id)
    if link.source_wiki_page_id is not None:
        return (WIKI_PAGE, link.source_wiki_page_id)
    if journal_issue_id is not None:
        return (ISSUE, journal_issue_id)
    if journal_page_id is not None:
        return (WIKI_PAGE, journal_page_id)
    return None
