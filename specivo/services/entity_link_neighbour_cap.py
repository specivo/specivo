"""The cap of the neighbour reads (``entity_link_neighbours``): what the reader may see, as SQL, and the limit.

:class:`NeighbourCap` gives each edge-family query of one node:

- the reader's checks as SQL, applied before the limit, mirroring
  ``_Reader.filter`` (the issue visibility predicate, live pages of readable
  wikis, readable comments, the own-wiki reading of ``[[KEY:Page]]``, links
  to missing targets only where the reader could see the target, files only
  where the reader may open their container). A row the reader cannot see
  never takes a place under the cap and never marks the read truncated;
- the read's time window;
- the limit, counted in distinct neighbours (:meth:`NeighbourCap.ranked`):
  the first ``limit`` far ends in order of their first edge, each with at
  most ``ENTITY_LINKS_EDGES_PER_NEIGHBOUR`` edges, found among a bounded
  batch of the family's first rows. ``hit`` records that more neighbours,
  or more edges to one, were left out.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, exists, false, func, or_, select, true
from sqlalchemy.orm import aliased

from specivo.core.constants import ENTITY_LINKS_EDGES_PER_NEIGHBOUR
from specivo.core.sql_ids import id_in, id_not_in
from specivo.core.time_window import TimeWindow
from specivo.models.attachment import Attachment
from specivo.models.entity_link import TARGET_ISSUE, TARGET_WIKI_PAGE, EntityLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.wiki import Wiki, WikiPage
from specivo.services.api_key_scope import acts_as_admin, is_global_admin, scope_clause

if TYPE_CHECKING:
    from sqlalchemy import Select, Subquery
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.services.entity_link_decisions import DecisionEdges


@dataclass(slots=True)
class NeighbourCap:
    """At most ``limit`` neighbours per edge family of a node, each family filtered for the reader in SQL first.

    *items* is the reader's ``DecisionEdges``: it gives the issue, page and
    comment checks as SQL and the readable projects, and (through its
    ``HubReader``) the read's window and the reader.
    """

    limit: int
    items: DecisionEdges
    hit: bool = False
    per_neighbour: int = ENTITY_LINKS_EDGES_PER_NEIGHBOUR

    @property
    def window(self) -> TimeWindow:
        return self.items.hubs.window

    @property
    def fetch(self) -> int:
        """The rows (or neighbours) a query reads: one more than it keeps, to tell "exactly the limit" from "more"."""
        return self.limit + 1

    @property
    def anonymous(self) -> bool:
        return bool(self.items.hubs.user.is_anonymous)

    def keep[T](self, rows: Sequence[T]) -> Sequence[T]:
        """The first ``limit`` of *rows* (read with :attr:`fetch`); note when one was left out."""
        if len(rows) > self.limit:
            self.hit = True
            return rows[: self.limit]
        return rows

    # -- distinct neighbours ----------------------------------------------------------

    @property
    def batch(self) -> int:
        """The rows a ranked read looks at first: room for every kept neighbour with all its edges."""
        return self.fetch * (self.per_neighbour + 1)

    def ranked(self, stmt: Select[Any], row_id: Any, neighbour: Any, *, whole: bool = False) -> Subquery:
        """*stmt*'s rows ranked by neighbour: ``rid``, ``rn`` (edge within its neighbour), ``dr`` (neighbour), ``n``.

        Neighbours come in order of their first row. Only the first
        :attr:`batch` rows by id are ranked (``n`` is how many there were),
        unless *whole*: the neighbours seen in those rows are exactly the
        first ones of the family, so a hub of tens of thousands of edges
        reads a bounded set. :meth:`needs_whole` says when the batch was too
        small to tell; :meth:`keep_ranked` reads the ranks back.
        """
        base = stmt.with_only_columns(row_id.label("rid"), neighbour.label("nkey"), maintain_column_froms=True)
        if not whole:
            base = base.order_by(row_id).limit(self.batch)
        rows = base.subquery()
        inner = select(
            rows.c.rid,
            func.row_number().over(partition_by=rows.c.nkey, order_by=rows.c.rid).label("rn"),
            func.min(rows.c.rid).over(partition_by=rows.c.nkey).label("first"),
            func.count().over().label("n"),
        ).subquery()
        ranks = select(
            inner.c.rid, inner.c.rn, inner.c.n, func.dense_rank().over(order_by=inner.c.first).label("dr")
        ).subquery()
        return (
            select(ranks.c.rid, ranks.c.rn, ranks.c.dr, ranks.c.n)
            .where(ranks.c.rn <= self.per_neighbour + 1, ranks.c.dr <= self.fetch)
            .subquery()
        )

    def needs_whole(self, ranks: Sequence[tuple[int, int, int]]) -> bool:
        """The batch (``(rn, dr, n)`` per row) was full yet held too few neighbours: rank the whole family.

        With :attr:`fetch` neighbours in the batch they are the right ones and
        the read is marked truncated anyway; a kept neighbour may then show
        fewer of its edges than the bound, never more.
        """
        return bool(ranks) and ranks[0][2] >= self.batch and max(dr for _, dr, _ in ranks) < self.fetch

    def keep_ranked[T](self, rows: Sequence[T], rank: Any) -> list[T]:
        """The *rows* within the limits (``rank(row)`` is its ``(rn, dr)``); note when one was left out."""
        kept: list[T] = []
        for row in rows:
            edge_rank, neighbour_rank = rank(row)
            if neighbour_rank > self.limit or edge_rank > self.per_neighbour:
                self.hit = True
            else:
                kept.append(row)
        return kept

    # -- what the reader may see, as SQL ----------------------------------------------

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
        # An alias: *page_id* may be a column of ``wiki_pages`` itself (a child page), which must not correlate.
        page: Any = aliased(WikiPage)
        found = (
            select(page.id)
            .join(Wiki, Wiki.id == page.wiki_id)
            .where(page.id == page_id, page.deleted_at.is_(None), id_in(Wiki.project_id, wikis))
        )
        return exists(found)

    async def own_reading(self) -> ColumnElement[bool]:
        """Not the own-wiki reading of a ``[[KEY:Page]]`` link whose ``KEY`` wiki the reader may read."""
        readable = await self.items.readable_wiki_ids()
        return or_(EntityLink.prefix_project_id.is_(None), id_not_in(EntityLink.prefix_project_id, readable))

    async def target_ok(self) -> ColumnElement[bool]:
        """The target of an outgoing text link: one the reader may see, or a missing one where they could see it."""
        return or_(
            EntityLink.target_issue_id.is_not(None) & await self.issue_ok(EntityLink.target_issue_id),
            EntityLink.target_wiki_page_id.is_not(None) & await self.page_ok(EntityLink.target_wiki_page_id),
            EntityLink.target_attachment_id.is_not(None) & await self._file_ok(EntityLink.target_attachment_id),
            and_(
                EntityLink.target_issue_id.is_(None),
                EntityLink.target_wiki_page_id.is_(None),
                EntityLink.target_attachment_id.is_(None),
                await self._missing_ok(),
            ),
        )

    async def _missing_ok(self) -> ColumnElement[bool]:
        """``_Reader._broken_visible`` as SQL: a missing issue where the reader views issues, and so on."""
        project, target_type = EntityLink.target_project_id, EntityLink.target_type
        issues = await self.items.readable_issue_ids()
        wikis = await self.items.readable_wiki_ids()
        other = true() if is_global_admin(self.items.hubs.user) else id_in(project, issues | wikis)
        return or_(
            and_(target_type == TARGET_WIKI_PAGE, id_in(project, wikis)),
            and_(target_type == TARGET_ISSUE, project.is_not(None), id_in(project, issues)),
            and_(target_type != TARGET_WIKI_PAGE, or_(target_type != TARGET_ISSUE, project.is_(None)), other),
        )

    async def _file_ok(self, attachment_id: Any) -> ColumnElement[bool]:
        """A file the reader may open (``AttachmentType.load_visible``): as its container; none if anonymous."""
        if self.anonymous:
            return false()
        comment: Any = aliased(Journal)
        on_wiki_comment: ColumnElement[bool] = false()
        if acts_as_admin(self.items.hubs.user):
            key_limit = scope_clause(comment.project_id)
            on_wiki_comment = and_(
                comment.wiki_page_id.is_not(None),
                await self.page_ok(comment.wiki_page_id),
                true() if key_limit is None else key_limit,
            )
        on_comment = exists(
            select(comment.id).where(
                comment.id == Attachment.container_id,
                or_(
                    and_(
                        comment.issue_id.is_not(None),
                        await self.issue_ok(comment.issue_id),
                        self.items.note_clause(comment),
                    ),
                    on_wiki_comment,
                ),
            )
        )
        found = select(Attachment.id).where(
            Attachment.id == attachment_id,
            or_(
                and_(Attachment.container_type == "Issue", await self.issue_ok(Attachment.container_id)),
                and_(Attachment.container_type == "WikiPage", await self.page_ok(Attachment.container_id)),
                and_(Attachment.container_type == "Journal", on_comment),
            ),
        )
        return exists(found)

    def note_ok(self) -> ColumnElement[bool]:
        """No comment (an outer-joined ``Journal``), or one the reader may read."""
        return self.items.note_clause(Journal)

    # -- the read's window, for parent/child edges ----------------------------------

    def child_page_window(self) -> ColumnElement[bool]:
        """A child page's edge is dated by its creation (``entity_link_time``): the whole window applies."""
        return self.window.clause(WikiPage.created_at)

    def child_issue_window(self, parent_id: int) -> ColumnElement[bool]:
        """A child issue's edge is dated by its newest change of parent, else its creation; never before creation.

        So ``until`` and ``as_of`` bound the creation, and ``since`` keeps a child
        created since, or one moved under *parent_id* since (``EdgeClock`` then
        dates it exactly). Never stricter than the clock, which checks again.
        """
        from specivo.models.journal import JournalDetail

        window = self.window
        parts: list[ColumnElement[bool]] = [window.created_clause(Issue.created_at)]
        if window.until is not None:
            parts.append(Issue.created_at < window.until)
        if window.since is not None:
            moved = exists(
                select(JournalDetail.id)
                .join(Journal, Journal.id == JournalDetail.journal_id)
                .where(
                    Journal.issue_id == Issue.id,
                    Journal.created_at >= window.since,
                    Journal.is_private.is_(False),
                    JournalDetail.property == "attr",
                    JournalDetail.prop_key == "parent_id",
                    JournalDetail.new_value == str(parent_id),
                )
            )
            parts.append(or_(Issue.created_at >= window.since, moved))
        return and_(true(), *parts)
