"""The neighbour reads of a whole frontier: each edge family read once per depth level, not once per node.

``EntityLinkService.get_links`` and ``get_project_graph`` read the edges of
every node of a frontier (the root, then its neighbours at depth 2, or the
seeds of a project graph). :func:`frontier_edges` reads each edge family of
the frontier's issues and pages in one statement for all of them (two when
both types have the family): text links out and in, relations, parents,
children, files, commits, pull requests, tags, fields, concepts and
similar-item suggestions. A family capped per node runs as one ``LATERAL``
read per node inside the statement (``entity_link_frontier_ranks``), so each
node keeps exactly what a read of that node alone kept.

Every capped family keeps in SQL, before its limit, only the rows the
reader's own filter (``GraphReader.filter``) would keep (:class:`NeighbourCap`):
the far end an issue or live page the reader may see, a text link's comment
one they may read, not the own-wiki reading of a ``[[KEY:Page]]`` link they
see as a link into ``KEY``, inside the read's time window. So content the
reader cannot see never takes a place under the cap, and the reader checks
every edge again afterwards. A family with more than ``limit`` neighbours
sets ``cap.hit``, which marks the graph ``truncated``.

The edges come back node by node in frontier order and, for each node, in the
order of its families, exactly as reading the nodes one by one listed them:
the first sighting of an edge or a node decides where it is shown.

Hubs (tags, versions, people, concepts) list their visible members one hub at
a time (``HubReader.member_edges``, at most a few hubs per frontier).
Decisions and meetings are read in batches by ``GraphReader.batched_edges``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy import Integer, Text, bindparam, func, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.sql_ids import id_in
from specivo.models.attachment import Attachment
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.repository import RepositoryCommit, RepositoryIntegration
from specivo.models.tag import TagLink
from specivo.models.wiki import WikiPage
from specivo.services.entity_link_concepts import KIND_MENTIONS, items_concept_edges
from specivo.services.entity_link_frontier_links import (
    ID_COLUMN,
    relations_into,
    relations_of,
    text_in_of,
    text_out_of,
)
from specivo.services.entity_link_frontier_ranks import limited_per_node
from specivo.services.entity_link_kinds import (
    KIND_ATTACHMENT,
    KIND_CHILD,
    KIND_COMMIT,
    KIND_PARENT,
    KIND_PULL_REQUEST,
    KIND_RELATION,
    KIND_SIMILAR,
    STORED_LINK_KINDS,
)
from specivo.services.entity_link_model import NodeKey, _RawEdge
from specivo.services.entity_link_neighbour_cap import NeighbourCap
from specivo.services.entity_link_neighbours import hierarchy_edge
from specivo.services.entity_link_nodes import (
    COMMITS_KEY,
    FIELD_COLUMNS,
    FIELD_KINDS,
    HUB_TYPES,
    KIND_TAGGED,
    NODE_TAG,
    field_edges,
    hub_edge,
    metadata_commit_edges,
    metadata_shas,
)
from specivo.services.entity_link_types import COMMIT, ISSUE, PULL_REQUEST, WIKI_PAGE

#: Edges by node, one family.
Family = dict[NodeKey, list[_RawEdge]]
_ITEM_TYPES = (ISSUE, WIKI_PAGE)


async def frontier_edges(
    session: AsyncSession,
    frontier: Sequence[NodeKey],
    direction: str,
    kinds: frozenset[str],
    cap: NeighbourCap,
    model_id: int | None = None,
) -> list[_RawEdge]:
    """The edges of every node of *frontier*, node by node, each node's families in their fixed order.

    ``out``: what a node links to, plus all its relations, its parent,
    children, files, commits, pull requests and hubs; ``in``: text links to
    it, relations stored towards it and the symmetric ones, its parent and its
    children, and a hub's members; ``both``: the two. ``similar`` suggestions
    (of embedding model *model_id*) are read from either end, whatever the
    direction.
    """
    items = [node for node in frontier if node[0] in _ITEM_TYPES]
    families = await _FrontierRead(session, items, direction, kinds, cap, model_id).families()
    edges: list[_RawEdge] = []
    for node in frontier:
        if node[0] in HUB_TYPES:
            # A hub's members point at it; the reader's hubs list only those the reader may see.
            if direction != "out":
                edges.extend(await cap.items.hubs.member_edges(node, kinds, cap.limit))
            continue
        for family in families:
            edges.extend(family.get(node, ()))
    return edges


class _FrontierRead:
    """The families of one frontier's issues and pages, each read once for all of them."""

    def __init__(
        self,
        session: AsyncSession,
        items: list[NodeKey],
        direction: str,
        kinds: frozenset[str],
        cap: NeighbourCap,
        model_id: int | None,
    ) -> None:
        self.session = session
        self.items = items
        self.direction = direction
        self.kinds = kinds
        self.cap = cap
        self.model_id = model_id
        self.ids = {node_type: sorted({int(n[1]) for n in items if n[0] == node_type}) for node_type in _ITEM_TYPES}

    async def families(self) -> list[Family]:
        """Every family the read asks for, in the order a node lists them."""
        if not self.items:
            return []
        out: list[Family] = []
        if KIND_SIMILAR in self.kinds:
            out.append(await self._similar(self.model_id))
        text_kinds = self.kinds & STORED_LINK_KINDS
        if text_kinds and self.direction in ("out", "both"):
            out.append(await self._per_type(lambda t, ids: text_out_of(self.session, t, ids, text_kinds, self.cap)))
        if text_kinds and self.direction in ("in", "both"):
            out.append(await self._per_type(lambda t, ids: text_in_of(self.session, t, ids, text_kinds, self.cap)))
        if self.direction == "in":
            return out + await self._structured_in()
        return out + await self._structured_out()

    async def _per_type(self, read: Callable[[str, list[int]], Any], types: Sequence[str] = _ITEM_TYPES) -> Family:
        """*read* (by node id) for the issues, then the pages, keyed by node."""
        family: Family = {}
        for node_type in types:
            if self.ids[node_type]:
                found = await read(node_type, self.ids[node_type])
                family.update({(node_type, node_id): edges for node_id, edges in found.items()})
        return family

    # -- structured edges ------------------------------------------------------------

    async def _structured_in(self) -> list[Family]:
        """Relations that point at each issue, then the parent (``child`` edge), then the children (``parent``)."""
        out: list[Family] = []
        if KIND_RELATION in self.kinds:
            out.append(await self._per_type(lambda _t, ids: relations_into(self.session, ids, self.cap), (ISSUE,)))
        if KIND_CHILD in self.kinds:
            out.append(await self._parents(from_child=False))
        if KIND_PARENT in self.kinds:
            out.append(await self._children(from_child=True))
        return out

    async def _structured_out(self) -> list[Family]:
        """Relations, parent, children, files, commits, pull requests, then the hubs."""
        out: list[Family] = []
        if KIND_RELATION in self.kinds:
            out.append(await self._per_type(lambda _t, ids: relations_of(self.session, ids, self.cap), (ISSUE,)))
        if KIND_PARENT in self.kinds:
            out.append(await self._parents(from_child=True))
        if KIND_CHILD in self.kinds:
            out.append(await self._children(from_child=False))
        if KIND_ATTACHMENT in self.kinds and not self.cap.anonymous:
            # The API leaves attachments out of every anonymous answer (``AttachmentType.load_visible``).
            out.append(await self._attachments())
        commits = await self._repository(KIND_COMMIT) if KIND_COMMIT in self.kinds else {}
        out.append(commits)
        if KIND_PULL_REQUEST in self.kinds:
            out.append(await self._repository(KIND_PULL_REQUEST))
        linked = {node: [e.target for e in edges] for node, edges in commits.items()}
        out.append(await items_hub_edges(self.session, self.ids[ISSUE], self.ids[WIKI_PAGE], self.kinds, linked))
        return out

    async def _parents(self, *, from_child: bool) -> Family:
        """Each item's parent (read whole: the reader checks it), as its ``parent`` or the parent's ``child`` edge."""

        async def read(node_type: str, ids: list[int]) -> dict[int, list[_RawEdge]]:
            model: Any = Issue if node_type == ISSUE else WikiPage
            rows = await self.session.execute(
                select(model.id, model.parent_id).where(id_in(model.id, ids), model.parent_id.is_not(None))
            )
            return {
                child_id: [hierarchy_edge(node_type, child_id, parent_id, from_child=from_child)]
                for child_id, parent_id in rows
            }

        return await self._per_type(read)

    async def _children(self, *, from_child: bool) -> Family:
        """Each item's children the reader may see, oldest first, at most the cap's limit (one neighbour each).

        The window applies as the edge's time allows
        (``NeighbourCap.child_page_window``, ``child_issue_window``).
        """
        cap = self.cap
        issue_clause = await cap.items.hubs.issue_clause()
        page_ok = await cap.page_ok(WikiPage.id)

        def issue_children(node: Any) -> Any:
            stmt = select(Issue.id).where(Issue.parent_id == node, cap.child_issue_window(node))
            return stmt if issue_clause is None else stmt.where(issue_clause)

        def page_children(node: Any) -> Any:
            return select(WikiPage.id).where(WikiPage.parent_id == node, page_ok, cap.child_page_window())

        async def read(node_type: str, ids: list[int]) -> dict[int, list[_RawEdge]]:
            build = issue_children if node_type == ISSUE else page_children
            found = await limited_per_node(self.session, ID_COLUMN[node_type], ids, build, cap.fetch)
            return {
                parent_id: [
                    hierarchy_edge(node_type, child_id, parent_id, from_child=from_child)
                    for child_id in cap.keep(children)
                ]
                for parent_id, children in found.items()
            }

        return await self._per_type(read)

    async def _attachments(self) -> Family:
        """The files of each issue and page, oldest first, at most the cap's limit."""
        window = self.cap.window

        async def read(node_type: str, ids: list[int]) -> dict[int, list[_RawEdge]]:
            container = "Issue" if node_type == ISSUE else "WikiPage"

            def files(node: Any) -> Any:
                return select(Attachment.id).where(
                    Attachment.container_type == container,
                    Attachment.container_id == node,
                    window.clause(Attachment.created_at),
                )

            found = await limited_per_node(self.session, ID_COLUMN[node_type], ids, files, self.cap.fetch)
            return {
                node_id: [
                    _RawEdge((node_type, node_id), ("attachment", file_id), KIND_ATTACHMENT)
                    for file_id in self.cap.keep(file_ids)
                ]
                for node_id, file_ids in found.items()
            }

        return await self._per_type(read)

    async def _repository(self, kind: str) -> Family:
        """The commits or pull requests a repository linked to each issue (dated by the link row)."""
        from specivo.models.repository import IssueCommitLink, IssuePullRequestLink

        link: Any = IssueCommitLink if kind == KIND_COMMIT else IssuePullRequestLink
        item_type, column = (COMMIT, link.commit_id) if kind == KIND_COMMIT else (PULL_REQUEST, link.pull_request_id)
        window = self.cap.window

        async def read(_node_type: str, ids: list[int]) -> dict[int, list[_RawEdge]]:
            def linked(node: Any) -> Any:
                return select(column).where(link.issue_id == node, window.clause(link.created_at))

            found = await limited_per_node(self.session, Issue.id, ids, linked, self.cap.fetch)
            return {
                issue_id: [_RawEdge((ISSUE, issue_id), (item_type, item_id), kind) for item_id in self.cap.keep(items)]
                for issue_id, items in found.items()
            }

        return await self._per_type(read, (ISSUE,))

    # -- suggestions -----------------------------------------------------------------

    async def _similar(self, model_id: int | None) -> Family:
        """The open suggested links of each item, labelled with their score; the reader filters them."""
        from specivo.models.link_suggestion import EntitySuggestion
        from specivo.services.link_suggestion_service import pending_suggestions_of

        ends_ok = []
        for end in ("source", "target"):
            issue_id = getattr(EntitySuggestion, f"{end}_issue_id")
            page_id = getattr(EntitySuggestion, f"{end}_wiki_page_id")
            ends_ok.append(
                or_(
                    issue_id.is_not(None) & await self.cap.issue_ok(issue_id),
                    page_id.is_not(None) & await self.cap.page_ok(page_id),
                )
            )
        items = [(t, int(i)) for t, i in self.items]
        found = await pending_suggestions_of(
            self.session, items, model_id, (ends_ok[0], ends_ok[1]), note_ok=self.cap.note_ok()
        )
        return {
            node: [
                _RawEdge(
                    node,
                    suggestion.other,
                    KIND_SIMILAR,
                    label=f"{suggestion.score:.3f}",
                    method=suggestion.method,
                    identity=(KIND_SIMILAR, suggestion.id),
                    suggested=True,
                )
                for suggestion in suggestions
            ]
            for node, suggestions in found.items()
        }


# ---------------------------------------------------------------------------
# Hub edges of the items
# ---------------------------------------------------------------------------


async def items_hub_edges(
    session: AsyncSession,
    issues: Iterable[int],
    pages: Iterable[int],
    kinds: frozenset[str],
    linked_commits: Mapping[NodeKey, Iterable[Any]],
) -> dict[NodeKey, list[_RawEdge]]:
    """The tags of each issue and page and, for an issue, its version, sprint, assignee, metadata values and commits.

    One query per edge family for all the items; each item's edges come in
    the order of a read of that item alone: tags, fields, concepts.
    *linked_commits* are, per issue, the commit nodes it already has from a
    connected repository; a hand-entered SHA naming one of them is not
    listed twice.
    """
    issue_ids, page_ids = sorted(set(issues)), sorted(set(pages))
    tags: dict[NodeKey, list[_RawEdge]] = {}
    if KIND_TAGGED in kinds:
        for column, node_type, ids in (
            (TagLink.issue_id, "issue", issue_ids),
            (TagLink.wiki_page_id, "wiki_page", page_ids),
        ):
            if not ids:
                continue
            stmt = select(column, TagLink.tag_id).where(id_in(column, ids)).order_by(column, TagLink.tag_id)
            for item_id, tag_id in await session.execute(stmt):
                node: NodeKey = (node_type, item_id)
                tags.setdefault(node, []).append(hub_edge(node, (NODE_TAG, tag_id), KIND_TAGGED))
    fields: dict[NodeKey, list[_RawEdge]] = {}
    if issue_ids and kinds & (FIELD_KINDS | {"commit"}):
        fields = await _issuefield_edges(session, issue_ids, kinds, linked_commits)
    concepts = await items_concept_edges(session, set(issue_ids), set(page_ids)) if KIND_MENTIONS in kinds else {}
    edges: dict[NodeKey, list[_RawEdge]] = {}
    for family in (tags, fields, concepts):
        for node, found in family.items():
            edges.setdefault(node, []).extend(found)
    return edges


async def _issuefield_edges(
    session: AsyncSession, ids: list[int], kinds: frozenset[str], linked_commits: Mapping[NodeKey, Iterable[Any]]
) -> dict[NodeKey, list[_RawEdge]]:
    rows = (
        await session.execute(
            select(*FIELD_COLUMNS).join(Project, Project.id == Issue.project_id).where(id_in(Issue.id, ids))
        )
    ).all()
    shas = (
        {row.id: metadata_shas((row.issue_metadata or {}).get(COMMITS_KEY)) for row in rows}
        if "commit" in kinds
        else {}
    )
    known = await _known_commits(session, {(row.project_id, sha) for row in rows for sha in shas.get(row.id, ())})
    edges: dict[NodeKey, list[_RawEdge]] = {}
    for row in rows:
        node: NodeKey = ("issue", row.id)
        found = edges.setdefault(node, field_edges(row, kinds))
        if shas.get(row.id):
            linked = set(linked_commits.get(node, ()))
            found.extend(metadata_commit_edges(node, shas[row.id], known.get(row.project_id, []), linked))
    return edges


async def _known_commits(session: AsyncSession, typed: set[tuple[int, str]]) -> dict[int, list[tuple[int, str]]]:
    """The repository commits each typed ``(project id, SHA prefix)`` may name, per project, in commit id order.

    One statement for the whole frontier: the pairs are two arrays, unnested
    together (so no bind list grows with them).
    """
    if not typed:
        return {}
    pairs = sorted(typed)
    wanted = (
        func.unnest(
            bindparam(None, [project for project, _ in pairs], type_=ARRAY(Integer)),
            bindparam(None, [sha for _, sha in pairs], type_=ARRAY(Text)),
        )
        .table_valued("project_id", "prefix")
        .render_derived(name="typed")
    )
    stmt = (
        select(RepositoryIntegration.project_id, RepositoryCommit.id, RepositoryCommit.sha)
        .distinct()
        .join(RepositoryIntegration, RepositoryIntegration.id == RepositoryCommit.integration_id)
        .join(
            wanted,
            (wanted.c.project_id == RepositoryIntegration.project_id)
            & RepositoryCommit.sha.startswith(wanted.c.prefix, autoescape=False),
        )
        .order_by(RepositoryIntegration.project_id, RepositoryCommit.id)
    )
    known: dict[int, list[tuple[int, str]]] = {}
    for project_id, commit_id, sha in await session.execute(stmt):
        known.setdefault(project_id, []).append((commit_id, sha))
    return known
