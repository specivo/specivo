"""The neighbour reads of one issue or wiki page: text links, relations, parent and children, files, commits.

``EntityLinkService._raw_edges`` reads each edge family of a node with one
query. Given a :class:`NeighbourCap` (every graph read passes one), each
query:

- keeps in SQL, before its limit, only the rows the reader's own filter
  (``_Reader.filter``) would keep: the far end an issue or live page the
  reader may see, a text link's comment one they may read, not the
  own-wiki reading of a ``[[KEY:Page]]`` link they see as a link into
  ``KEY``, and inside the read's time window where the edge's time is its
  own row's ``created_at``. So content the reader cannot see never takes a
  place under the cap, and a hidden neighbour is never counted. The reader
  checks every edge again afterwards, so the result is exactly as strict
  as without the SQL checks; what those checks cannot judge (attachments,
  links to missing targets) is left to the reader alone;
- reads at most ``limit + 1`` rows and keeps ``limit``: a family with more
  sets ``hit``, which marks the graph ``truncated`` (the "more" hint of
  the REST, web and MCP answers).

An issue mentioned 75,000 times, or an epic with 50,000 children, is read in
a few bounded queries, and no statement ever binds more ids than the cap.
Without a cap (``link_review``, which looks for one known link) a family is
read whole and unfiltered.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, any_, exists, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from specivo.core.sql_ids import id_in, id_not_in
from specivo.core.time_window import TimeWindow
from specivo.models.attachment import Attachment
from specivo.models.entity_link import (
    KIND_ATTACHMENT_LINK,
    KIND_TYPED_LINK,
    TARGET_ATTACHMENT,
    TARGET_ISSUE,
    EntityLink,
)
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.relation import IssueRelation
from specivo.models.wiki import Wiki, WikiPage
from specivo.services.entity_link_kinds import (
    KIND_ATTACHMENT,
    KIND_CHILD,
    KIND_COMMIT,
    KIND_PARENT,
    KIND_PULL_REQUEST,
    KIND_RELATION,
)
from specivo.services.entity_link_model import NodeKey, _RawEdge
from specivo.services.entity_link_nodes import item_hub_edges
from specivo.services.entity_link_types import ATTACHMENT, COMMIT, ISSUE, PULL_REQUEST, WIKI_PAGE, item_ref

if TYPE_CHECKING:
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.services.entity_link_decisions import DecisionEdges


@dataclass(slots=True)
class NeighbourCap:
    """At most ``limit`` rows of each edge family of a node, each filtered for the reader in SQL first.

    *items* is the reader's ``DecisionEdges``: it gives the issue, page and
    comment checks as SQL, and (through its ``HubReader``) the read's window.
    ``hit`` records that a family had more rows than ``limit``.
    """

    limit: int
    items: DecisionEdges
    hit: bool = False

    @property
    def window(self) -> TimeWindow:
        return self.items.hubs.window

    def keep[T](self, rows: Sequence[T]) -> Sequence[T]:
        """The first ``limit`` of *rows* (read with :meth:`fetch`, so at most one more); note when one was left out."""
        if len(rows) > self.limit:
            self.hit = True
            return rows[: self.limit]
        return rows

    @property
    def fetch(self) -> int:
        """The rows a query reads: one more than it keeps, to tell "exactly the limit" from "more"."""
        return self.limit + 1

    async def issue_ok(self, issue_id: Any) -> ColumnElement[bool]:
        """*issue_id* (a column) names an issue the reader may see: one primary-key probe per row."""
        clause = await self.items.hubs.issue_clause()
        found = select(Issue.id).where(Issue.id == issue_id)
        return exists(found if clause is None else found.where(clause))

    async def page_ok(self, page_id: Any) -> ColumnElement[bool]:
        """*page_id* (a column) names a live page of a wiki the reader may read (module on)."""
        wikis = await self.items.readable_wiki_ids()
        if not wikis:
            return false()
        found = (
            select(WikiPage.id)
            .join(Wiki, Wiki.id == WikiPage.wiki_id)
            .where(WikiPage.id == page_id, WikiPage.deleted_at.is_(None), id_in(Wiki.project_id, wikis))
        )
        return exists(found)

    async def own_reading(self) -> ColumnElement[bool]:
        """Not the own-wiki reading of a ``[[KEY:Page]]`` link whose ``KEY`` wiki the reader may read."""
        readable = await self.items.readable_wiki_ids()
        return or_(EntityLink.prefix_project_id.is_(None), id_not_in(EntityLink.prefix_project_id, readable))


# ---------------------------------------------------------------------------
# Text links (``entity_links``)
# ---------------------------------------------------------------------------


async def text_edges_out(
    session: AsyncSession,
    node: NodeKey,
    kinds: frozenset[str],
    cap: NeighbourCap | None = None,
    link_id: int | None = None,
) -> list[_RawEdge]:
    """The text links written in *node* (its own text and its comments) of *kinds*; only *link_id* when given."""
    node_type, node_id = node
    # An alias, so the comment ids never correlate with the comment joined below.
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
    stmt = select(EntityLink).where(or_(own, in_comments), EntityLink.kind.in_(kinds))
    if link_id is not None:
        stmt = stmt.where(EntityLink.id == link_id)
    stmt = stmt.order_by(EntityLink.id)
    if cap is not None:
        stmt = (
            stmt.outerjoin(Journal, Journal.id == EntityLink.source_journal_id)
            .where(
                cap.items.note_clause(Journal),
                or_(EntityLink.target_issue_id.is_(None), await cap.issue_ok(EntityLink.target_issue_id)),
                or_(EntityLink.target_wiki_page_id.is_(None), await cap.page_ok(EntityLink.target_wiki_page_id)),
                await cap.own_reading(),
                cap.window.clause(EntityLink.created_at),
            )
            .limit(cap.fetch)
        )
    links: Sequence[EntityLink] = (await session.execute(stmt)).scalars().all()
    if cap is not None:
        links = cap.keep(links)
    return [_out_edge(node, link) for link in links]


def _out_edge(node: NodeKey, link: EntityLink) -> _RawEdge:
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


async def text_edges_in(
    session: AsyncSession, node: NodeKey, kinds: frozenset[str], cap: NeighbourCap | None = None
) -> list[_RawEdge]:
    """The text links that point at *node*, each from the issue or page whose text (or comment) holds it."""
    node_type, node_id = node
    column = {ISSUE: EntityLink.target_issue_id, WIKI_PAGE: EntityLink.target_wiki_page_id}.get(node_type)
    if column is None:
        return []
    stmt = (
        select(EntityLink, Journal.issue_id, Journal.wiki_page_id)
        .outerjoin(Journal, Journal.id == EntityLink.source_journal_id)
        .where(column == node_id, EntityLink.kind.in_(kinds))
        .order_by(EntityLink.id)
    )
    if cap is not None:
        stmt = stmt.where(await _visible_source(cap, node), *await _visible_link(cap)).limit(cap.fetch)
    rows: Sequence[Any] = (await session.execute(stmt)).all()
    if cap is not None:
        rows = cap.keep(rows)
    edges = []
    for link, journal_issue_id, journal_page_id in rows:
        source = link_source(link, journal_issue_id, journal_page_id)
        if source is None or source == node:
            continue
        edges.append(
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


async def _visible_source(cap: NeighbourCap, node: NodeKey) -> ColumnElement[bool]:
    """The issue or page whose text (or comment) holds the link: one the reader may see, and not *node* itself."""
    source_issue = func.coalesce(EntityLink.source_issue_id, Journal.issue_id)
    source_page = func.coalesce(EntityLink.source_wiki_page_id, Journal.wiki_page_id)
    own = source_issue if node[0] == ISSUE else source_page
    return and_(
        or_(
            source_issue.is_not(None) & await cap.issue_ok(source_issue),
            source_page.is_not(None) & await cap.page_ok(source_page),
        ),
        func.coalesce(own, 0) != node[1],
    )


async def _visible_link(cap: NeighbourCap) -> list[ColumnElement[bool]]:
    """A text link's comment the reader may read, its own-wiki reading, and the read's window."""
    return [cap.items.note_clause(Journal), await cap.own_reading(), cap.window.clause(EntityLink.created_at)]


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


async def issue_edges_out(
    session: AsyncSession, node: NodeKey, kinds: frozenset[str], cap: NeighbourCap | None = None
) -> list[_RawEdge]:
    """An issue's relations, parent, children, attachments, commits, pull requests and hubs, in that order."""
    edges: list[_RawEdge] = []
    if KIND_RELATION in kinds:
        edges.extend(await relation_edges(session, node, cap))
    edges.extend(await hierarchy_edges(session, Issue, node, kinds, cap))
    edges.extend(await attachment_edges(session, "Issue", node, kinds, cap))
    if KIND_COMMIT in kinds:
        edges.extend(await _repository_edges(session, node, KIND_COMMIT, cap))
    if KIND_PULL_REQUEST in kinds:
        edges.extend(await _repository_edges(session, node, KIND_PULL_REQUEST, cap))
    linked = {e.target for e in edges if e.kind == KIND_COMMIT}
    edges.extend(await item_hub_edges(session, node, kinds, linked_commits=linked))
    return edges


async def _repository_edges(
    session: AsyncSession, node: NodeKey, kind: str, cap: NeighbourCap | None
) -> list[_RawEdge]:
    """The commits or pull requests a repository linked to the issue (visible with it)."""
    from specivo.models.repository import IssueCommitLink, IssuePullRequestLink

    if kind == KIND_COMMIT:
        item_type, column, issue_column = COMMIT, IssueCommitLink.commit_id, IssueCommitLink.issue_id
    else:
        item_type, column, issue_column = (
            PULL_REQUEST,
            IssuePullRequestLink.pull_request_id,
            IssuePullRequestLink.issue_id,
        )
    stmt = select(column).where(issue_column == node[1]).order_by(column)
    ids: Sequence[Any] = (await session.execute(_limited(stmt, cap))).scalars().all()
    return [_RawEdge(node, (item_type, item_id), kind) for item_id in _kept(ids, cap)]


async def structured_edges_in(
    session: AsyncSession, node: NodeKey, kinds: frozenset[str], cap: NeighbourCap | None = None
) -> list[_RawEdge]:
    """Relations, parent and children of *node*, each drawn as pointing at *node*.

    A relation points at the issue it is stored towards (``A blocks B``
    points at B); a ``relates`` relation has no direction and points at
    both ends. The parent and the children are drawn from the other end:
    the parent with its ``child`` edge, each child with its ``parent`` edge.
    Attachments, commits and pull requests belong to *node* and only go out.
    """
    node_type, node_id = node
    model: type[Issue] | type[WikiPage]
    if node_type == ISSUE:
        model = Issue
    elif node_type == WIKI_PAGE:
        model = WikiPage
    else:
        return []
    edges: list[_RawEdge] = []
    if node_type == ISSUE and KIND_RELATION in kinds:
        edges.extend(await _relations_in(session, node, cap))
    if KIND_CHILD in kinds:
        parent_id = await session.scalar(select(model.parent_id).where(model.id == node_id))
        if parent_id is not None:
            edges.append(hierarchy_edge(node_type, node_id, parent_id, from_child=False))
    if KIND_PARENT in kinds:
        edges.extend(
            hierarchy_edge(node_type, child_id, node_id, from_child=True)
            for child_id in await _children(session, model, node_id, cap)
        )
    return edges


async def _relations_in(session: AsyncSession, node: NodeKey, cap: NeighbourCap | None) -> list[_RawEdge]:
    from specivo.services.relation_service import RELATION_TYPES

    node_id = node[1]
    symmetric = [name for name, info in RELATION_TYPES.items() if info["sym"] == name]
    towards = IssueRelation.issue_to_id == node_id
    both_ways = (IssueRelation.issue_from_id == node_id) & IssueRelation.relation_type.in_(symmetric)
    if cap is not None:
        towards &= await cap.issue_ok(IssueRelation.issue_from_id)
        both_ways &= await cap.issue_ok(IssueRelation.issue_to_id)
    stmt = select(IssueRelation).where(or_(towards, both_ways)).order_by(IssueRelation.id)
    if cap is not None:
        stmt = stmt.where(cap.window.clause(IssueRelation.created_at))
    rels: Sequence[IssueRelation] = (await session.execute(_limited(stmt, cap))).scalars().all()
    edges = []
    for rel in _kept(rels, cap):
        other = rel.issue_from_id if rel.issue_to_id == node_id else rel.issue_to_id
        edges.append(
            _RawEdge(
                (ISSUE, other), node, KIND_RELATION, relation_type=rel.relation_type, identity=(KIND_RELATION, rel.id)
            )
        )
    return edges


async def relation_edges(session: AsyncSession, node: NodeKey, cap: NeighbourCap | None = None) -> list[_RawEdge]:
    """The issue's relations, each labelled as seen from the issue."""
    from specivo.services.relation_service import RELATION_TYPES

    node_id = node[1]
    outgoing = IssueRelation.issue_from_id == node_id
    incoming = IssueRelation.issue_to_id == node_id
    stmt = select(IssueRelation).order_by(IssueRelation.id)
    if cap is None:
        stmt = stmt.where(or_(outgoing, incoming))
    else:
        stmt = stmt.where(
            or_(
                outgoing & await cap.issue_ok(IssueRelation.issue_to_id),
                incoming & await cap.issue_ok(IssueRelation.issue_from_id),
            ),
            cap.window.clause(IssueRelation.created_at),
        )
    rels: Sequence[IssueRelation] = (await session.execute(_limited(stmt, cap))).scalars().all()
    edges: list[_RawEdge] = []
    for rel in _kept(rels, cap):
        label: str | None
        if rel.issue_from_id == node_id:
            other, label = rel.issue_to_id, rel.relation_type
        else:
            other, label = rel.issue_from_id, RELATION_TYPES[rel.relation_type]["sym"]
        edges.append(
            _RawEdge(node, (ISSUE, other), KIND_RELATION, relation_type=label, identity=(KIND_RELATION, rel.id))
        )
    return edges


async def hierarchy_edges(
    session: AsyncSession,
    model: type[Issue] | type[WikiPage],
    node: NodeKey,
    kinds: frozenset[str],
    cap: NeighbourCap | None = None,
) -> list[_RawEdge]:
    """The parent, then the children, of an issue or a wiki page (*model*), as *kinds* asks."""
    node_type, node_id = node
    edges: list[_RawEdge] = []
    if KIND_PARENT in kinds:
        parent_id = await session.scalar(select(model.parent_id).where(model.id == node_id))
        if parent_id is not None:
            edges.append(hierarchy_edge(node_type, node_id, parent_id, from_child=True))
    if KIND_CHILD in kinds:
        edges.extend(
            hierarchy_edge(node_type, child_id, node_id, from_child=False)
            for child_id in await _children(session, model, node_id, cap)
        )
    return edges


async def _children(
    session: AsyncSession, model: type[Issue] | type[WikiPage], parent_id: int, cap: NeighbourCap | None
) -> Sequence[int]:
    """The children of an issue or page, oldest first: with *cap*, only those the reader may see, at most its limit.

    A child page is in its parent's wiki, which the reader reads (they see
    the parent), so only the trash decides; a child issue may be private or
    in another project.
    """
    stmt = select(model.id).where(model.parent_id == parent_id).order_by(model.id)
    if cap is not None:
        stmt = stmt.where(cap.window.created_clause(model.created_at))
        if model is WikiPage:
            stmt = stmt.where(WikiPage.deleted_at.is_(None))
        elif (clause := await cap.items.hubs.issue_clause()) is not None:
            stmt = stmt.where(clause)
    return _kept((await session.execute(_limited(stmt, cap))).scalars().all(), cap)


async def attachment_edges(
    session: AsyncSession, container_type: str, node: NodeKey, kinds: frozenset[str], cap: NeighbourCap | None = None
) -> list[_RawEdge]:
    """The attachments of the issue or page, when *kinds* asks for them."""
    if KIND_ATTACHMENT not in kinds:
        return []
    stmt = (
        select(Attachment.id)
        .where(Attachment.container_type == container_type, Attachment.container_id == node[1])
        .order_by(Attachment.id)
    )
    if cap is not None:
        stmt = stmt.where(cap.window.clause(Attachment.created_at))
    ids: Sequence[int] = (await session.execute(_limited(stmt, cap))).scalars().all()
    return [_RawEdge(node, (ATTACHMENT, attachment_id), KIND_ATTACHMENT) for attachment_id in _kept(ids, cap)]


def hierarchy_edge(node_type: str, child_id: int, parent_id: int, *, from_child: bool) -> _RawEdge:
    """The parent/child edge between two issues or two pages, read from the child (``parent``) or the parent."""
    child, parent = (node_type, child_id), (node_type, parent_id)
    identity = ("hierarchy", node_type, child_id, parent_id)
    if from_child:
        return _RawEdge(child, parent, KIND_PARENT, identity=identity)
    return _RawEdge(parent, child, KIND_CHILD, identity=identity)


def _limited(stmt: Any, cap: NeighbourCap | None) -> Any:
    return stmt if cap is None else stmt.limit(cap.fetch)


def _kept[T](rows: Sequence[T], cap: NeighbourCap | None) -> Sequence[T]:
    return rows if cap is None else cap.keep(rows)
