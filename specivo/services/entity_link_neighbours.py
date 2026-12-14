"""The edges of one link, read whole: text links written in an item, relations of an issue; shared helpers.

The graph reads of whole frontiers (``entity_link_frontier``) are capped and
filtered for the reader in SQL; this module holds what they share (how a
stored link becomes an edge, the far end its edges have in common) and the
plain, unfiltered reads of ``link_review``, which looks for one known link of
one item: :func:`text_edges_out` and :func:`relation_edges`.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING, Any

from sqlalchemy import any_, case, false, func, or_, select, union
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from specivo.core.sql_ids import id_in
from specivo.models.entity_link import (
    KIND_ATTACHMENT_LINK,
    KIND_TYPED_LINK,
    TARGET_ATTACHMENT,
    TARGET_ISSUE,
    EntityLink,
)
from specivo.models.journal import Journal
from specivo.models.relation import IssueRelation
from specivo.services.entity_link_kinds import KIND_CHILD, KIND_PARENT, KIND_RELATION
from specivo.services.entity_link_model import NodeKey, _RawEdge
from specivo.services.entity_link_types import ATTACHMENT, ISSUE, WIKI_PAGE, item_ref

if TYPE_CHECKING:
    from sqlalchemy.sql.elements import ColumnElement


# ---------------------------------------------------------------------------
# Text links (``entity_links``)
# ---------------------------------------------------------------------------


async def text_edges_out(
    session: AsyncSession, node: NodeKey, kinds: frozenset[str], link_id: int | None = None
) -> list[_RawEdge]:
    """The text links written in *node* (its own text and its comments) of *kinds*; only *link_id* when given."""
    node_type, node_id = node
    # An alias, so the comment ids never correlate with another journal.
    comment: Any = aliased(Journal)
    if node_type == ISSUE:
        own = EntityLink.source_issue_id == node_id
        journals = select(comment.id).where(comment.issue_id == node_id)
    elif node_type == WIKI_PAGE:
        own = EntityLink.source_wiki_page_id == node_id
        journals = select(comment.id).where(comment.wiki_page_id == node_id)
    else:
        return []
    # ``= ANY(ARRAY(...))``: an index condition, so the two sources are read through their indexes.
    in_comments = EntityLink.source_journal_id == any_(func.array(journals.scalar_subquery()))
    stmt = select(EntityLink).where(or_(own, in_comments), EntityLink.kind.in_(kinds)).order_by(EntityLink.id)
    if link_id is not None:
        stmt = stmt.where(EntityLink.id == link_id)
    return [out_edge(node, link) for link in (await session.execute(stmt)).scalars()]


def links_touching(issues: Collection[int], pages: Collection[int]) -> Any:
    """The ids of the stored links written in, or pointing at, one of *issues* or *pages*, as a subquery.

    A link written in a comment counts for the comment's issue or page. One
    single-column index probe per way in (own text, comment, target), joined
    by ``UNION``: an ``OR`` across the outer-joined ``journals`` would make
    PostgreSQL join every link with every journal instead.
    """
    link: Any = aliased(EntityLink)
    comment: Any = aliased(Journal)
    probes: list[Any] = []
    for ids, source, target, parent in (
        (issues, link.source_issue_id, link.target_issue_id, comment.issue_id),
        (pages, link.source_wiki_page_id, link.target_wiki_page_id, comment.wiki_page_id),
    ):
        if not ids:
            continue
        in_comments = select(comment.id).where(id_in(parent, ids))
        probes += [
            select(link.id).where(id_in(source, ids)),
            select(link.id).where(link.source_journal_id.in_(in_comments)),
            select(link.id).where(id_in(target, ids)),
        ]
    if not probes:
        return select(link.id).where(false())
    return union(*probes) if len(probes) > 1 else probes[0]


def target_key() -> ColumnElement[Any]:
    """What an outgoing text link points at, as one value: the far end its edges share."""
    missing = func.concat_ws(
        ":", "b", EntityLink.kind, EntityLink.target_type, EntityLink.target_project_id, EntityLink.target_ref
    )
    return case(
        (EntityLink.target_issue_id.is_not(None), func.concat("i", EntityLink.target_issue_id)),
        (EntityLink.target_wiki_page_id.is_not(None), func.concat("p", EntityLink.target_wiki_page_id)),
        (EntityLink.target_attachment_id.is_not(None), func.concat("a", EntityLink.target_attachment_id)),
        else_=missing,
    )


def out_edge(node: NodeKey, link: EntityLink) -> _RawEdge:
    """The edge of a text link written in *node*."""
    target = target_node(link)
    return _RawEdge(
        node,
        target,
        link.kind,
        label=link_label(link),
        via_journal_id=link.source_journal_id,
        broken_ref=None if target is not None else broken_ref(link),
        broken_project_id=link.target_project_id,
        broken_target_type=link.target_type,
        identity=("text", link.id),
        unless_wiki_of=link.prefix_project_id,
    )


def source_columns() -> tuple[Any, Any]:
    """The issue and the page whose text (or comment) holds a link; exactly one is set (``Journal`` outer-joined)."""
    return (
        func.coalesce(EntityLink.source_issue_id, Journal.issue_id),
        func.coalesce(EntityLink.source_wiki_page_id, Journal.wiki_page_id),
    )


def source_key() -> ColumnElement[Any]:
    """The source of an incoming text link, as one value: the far end its edges share."""
    source_issue, source_page = source_columns()
    return case((source_issue.is_not(None), func.concat("i", source_issue)), else_=func.concat("p", source_page))


def link_source(link: EntityLink, journal_issue_id: int | None, journal_page_id: int | None) -> NodeKey | None:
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


def link_label(link: EntityLink) -> str | None:
    """The label of a stored link's edge: the text as written, or a typed link's type."""
    return link.link_type if link.kind == KIND_TYPED_LINK else link.display_text


def target_node(link: EntityLink) -> NodeKey | None:
    if link.target_issue_id is not None:
        return (ISSUE, link.target_issue_id)
    if link.target_wiki_page_id is not None:
        return (WIKI_PAGE, link.target_wiki_page_id)
    if link.target_attachment_id is not None:
        return (ATTACHMENT, link.target_attachment_id)
    return None


def broken_ref(link: EntityLink) -> str:
    if link.target_type == TARGET_ISSUE:
        return link.target_ref
    if link.target_type == TARGET_ATTACHMENT:
        file_link = link.kind == KIND_ATTACHMENT_LINK
        return f"file:{link.target_ref}" if file_link else item_ref(ATTACHMENT, None, link.target_ref)
    # A placeholder, not a ref: the key is filled in when the edge is shown.
    return f"wiki:{{project}}/{link.target_ref}"


# ---------------------------------------------------------------------------
# Structured edges, read live from their own tables
# ---------------------------------------------------------------------------


async def relation_edges(session: AsyncSession, node: NodeKey) -> list[_RawEdge]:
    """The issue's relations, each labelled as seen from the issue."""
    from specivo.services.relation_service import RELATION_TYPES

    node_id = node[1]
    stmt = (
        select(IssueRelation)
        .where(or_(IssueRelation.issue_from_id == node_id, IssueRelation.issue_to_id == node_id))
        .order_by(IssueRelation.id)
    )
    edges: list[_RawEdge] = []
    for rel in (await session.execute(stmt)).scalars():
        label: str | None
        if rel.issue_from_id == node_id:
            other, label = rel.issue_to_id, rel.relation_type
        else:
            other, label = rel.issue_from_id, RELATION_TYPES[rel.relation_type]["sym"]
        edges.append(
            _RawEdge(node, (ISSUE, other), KIND_RELATION, relation_type=label, identity=(KIND_RELATION, rel.id))
        )
    return edges


def hierarchy_edge(node_type: str, child_id: int, parent_id: int, *, from_child: bool) -> _RawEdge:
    """The parent/child edge between two issues or two pages, read from the child (``parent``) or the parent."""
    child, parent = (node_type, child_id), (node_type, parent_id)
    identity = ("hierarchy", node_type, child_id, parent_id)
    if from_child:
        return _RawEdge(child, parent, KIND_PARENT, identity=identity)
    return _RawEdge(parent, child, KIND_CHILD, identity=identity)
