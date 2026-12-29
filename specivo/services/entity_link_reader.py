"""Batch visibility checks and node descriptions for one graph reader."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import ENTITY_LINKS_MAX_EDGES
from specivo.core.sql_ids import id_in
from specivo.models.entity_link import (
    TARGET_ISSUE,
    TARGET_WIKI_PAGE,
)
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.project import Project
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage
from specivo.services.api_key_scope import admin_reaches, is_global_admin
from specivo.services.entity_link_clients import frontier_client_edges
from specivo.services.entity_link_conversations import ConversationEdges, frontier_conversation_edges
from specivo.services.entity_link_decisions import DecisionEdges, frontier_decision_edges
from specivo.services.entity_link_kinds import KIND_SIMILAR
from specivo.services.entity_link_meetings import (
    MeetingEdges,
    frontier_meeting_edges,
)
from specivo.services.entity_link_model import (
    LinkEdge,
    LinkGraph,
    LinkNode,
    NodeKey,
    _RawEdge,
)
from specivo.services.entity_link_nodes import (
    HUB_TYPES,
    HubReader,
    attachment_counts,
)
from specivo.services.entity_link_people import frontier_people_edges
from specivo.services.entity_link_types import (
    ITEM_TYPES,
    issue_ref,
    issue_url,
    item_type,
    wiki_ref,
    wiki_url,
)
from specivo.services.link_provenance import fill as fill_provenance


class GraphReader:
    """Decides what one reader may see, in batches, and describes the nodes."""

    def __init__(self, session: AsyncSession, user: User) -> None:
        self.session = session
        self.user = user
        # Item type -> item id -> whether the reader may see it (``entity_link_types`` decides).
        self._visible: dict[str, dict[Any, bool]] = {name: {} for name in ITEM_TYPES}
        self._journals: dict[int, bool] = {}
        self._issue_projects: set[int] = set()
        self._wiki_projects: set[int] = set()
        self._scopes_loaded: set[int] = set()
        # Item node -> its display data (None: gone), described once per reader.
        self._described: dict[NodeKey, LinkNode | None] = {}
        self.hubs = HubReader(session, user)
        self.decisions = DecisionEdges(self.hubs)
        self.meetings = MeetingEdges(self.decisions)
        self.conversations = ConversationEdges(self.decisions)

    async def batched_edges(
        self, frontier: Sequence[NodeKey], direction: str, kinds: frozenset[str], cap: int
    ) -> list[_RawEdge]:
        """The edges read in batches for a whole frontier: people, clients, decisions, meetings and chats."""
        edges = await frontier_people_edges(self.hubs, frontier, direction, kinds, cap)
        edges.extend(await frontier_client_edges(self.hubs, frontier, direction, kinds, cap))
        edges.extend(await frontier_decision_edges(self.decisions, frontier, direction, kinds, cap))
        edges.extend(await frontier_meeting_edges(self.meetings, frontier, direction, kinds, cap))
        edges.extend(await frontier_conversation_edges(self.conversations, frontier, kinds, cap))
        return edges

    async def filter(self, edges: list[_RawEdge]) -> list[_RawEdge]:
        nodes: set[NodeKey] = set()
        journals: set[int] = set()
        for edge in edges:
            for endpoint in (edge.source, edge.target):
                if endpoint is not None:
                    nodes.add(endpoint)
            if edge.via_journal_id is not None:
                journals.add(edge.via_journal_id)
        await self._load_journals(journals)
        # Attachments, commits and pull requests make the visibility of their containers matter too.
        await self.load(nodes)
        await self.hubs.load(node for node in nodes if node[0] in HUB_TYPES)
        await self._load_broken_scopes(
            {e.broken_project_id for e in edges if e.broken_ref is not None}
            | {e.unless_wiki_of for e in edges if e.unless_wiki_of is not None}
        )
        return [edge for edge in self._merge_commit_edges(edges) if self._shows(edge)]

    def _merge_commit_edges(self, edges: list[_RawEdge]) -> list[_RawEdge]:
        """Keep a bare SHA when its linked commit is hidden and deduplicate visible commit edges."""
        merged: set[tuple[NodeKey | None, NodeKey | None]] = set()
        kept: list[_RawEdge] = []
        for edge in edges:
            if edge.fallback is not None and edge.target is not None:
                if not self.visible(edge.target):
                    edge.target = edge.fallback
                elif (edge.source, edge.target) in merged:
                    continue
                merged.add((edge.source, edge.target))
            kept.append(edge)
        return kept

    def _shows(self, e: _RawEdge) -> bool:
        """Whether the reader may see *e*, once ``filter`` has loaded what it needs."""
        if e.unless_wiki_of is not None and e.unless_wiki_of in self._wiki_projects:
            return False  # the own-wiki reading of [[KEY:Page]]: this reader sees the link into KEY's wiki
        return (
            (e.source is None or self.visible(e.source))
            and (e.target is not None and self.visible(e.target) or e.target is None and self._broken_visible(e))
            and (e.via_journal_id is None or self._journals.get(e.via_journal_id, False))
        )

    def _broken_visible(self, edge: _RawEdge) -> bool:
        """Whether a link to a missing target may be shown: only where the reader could see the target.

        A missing ``ACME-99`` is shown only to a reader who may view issues
        in ACME, and a missing wiki page only to one who may read ACME's wiki.
        Anyone else would otherwise learn that the project exists (a key of
        an unknown project is never stored) or, by comparing with the links
        to its existing issues, which are left out, which of them exist. So
        for them a missing target is left out exactly like a hidden one. An
        attachment named by id has no project to judge by and is left out.
        A missing wiki page of a project whose wiki module is off is left out
        for everyone, admins included.
        """
        if edge.broken_ref is None:
            return False
        project_id = edge.broken_project_id
        if edge.broken_target_type == TARGET_WIKI_PAGE:
            return project_id in self._wiki_projects
        if edge.broken_target_type == TARGET_ISSUE and project_id is not None:
            # The issue tracking module binds administrators too (``_load_broken_scopes``).
            return project_id in self._issue_projects
        if is_global_admin(self.user):
            return True
        if project_id is None:
            return False
        return project_id in self._issue_projects or project_id in self._wiki_projects

    async def _load_broken_scopes(self, project_ids: set[int | None]) -> None:
        """Record in which of *project_ids* the reader may view issues, and read the wiki (module on).

        The modules bind global admins too.
        """
        from specivo.services.permission_service import Permission, projects_granting

        wanted = {p for p in project_ids if p is not None} - self._scopes_loaded
        if not wanted:
            return
        projects = list((await self.session.execute(select(Project).where(id_in(Project.id, wanted)))).scalars())
        self._issue_projects |= await projects_granting(
            self.session, self.user, projects, Permission.VIEW_ISSUES, module=True
        )
        self._wiki_projects |= await projects_granting(
            self.session, self.user, projects, Permission.VIEW_WIKI, module=True
        )
        self._scopes_loaded |= wanted

    async def load(self, nodes: Iterable[NodeKey]) -> None:
        """Decide, in one batch per item type, which of the item *nodes* the reader may see.

        Hub nodes are left to ``self.hubs``. The answers are cached: a node
        is checked once per reader, however many reads share it.
        """
        by_type: dict[str, set[Any]] = defaultdict(set)
        for node_type, node_id in nodes:
            by_type[node_type].add(node_id)
        for name, handler in ITEM_TYPES.items():
            known = self._visible[name]
            ids = {i for i in by_type.get(name, ()) if not handler.needs_no_check(i)} - known.keys()
            if not ids:
                continue
            visible = await handler.load_visible(self, ids)
            for item_id in ids:
                known[item_id] = item_id in visible

    def visible(self, node: NodeKey) -> bool:
        """Whether the reader may see *node*, as loaded; an unknown type is ``UnknownItemTypeError``."""
        node_type, node_id = node
        if node_type in HUB_TYPES:
            return self.hubs.visible(node)
        if item_type(node_type).needs_no_check(node_id):
            return True
        return self._visible[node_type].get(node_id, False)

    async def _load_journals(self, ids: set[int]) -> None:
        ids = ids - self._journals.keys()
        if not ids:
            return
        # Private notes are shown to admins only, as on the issue page and in
        # the API, and to an admin's project-limited key only in its projects.
        private: dict[int, int] = {
            journal_id: project_id
            for journal_id, project_id in await self.session.execute(
                select(Journal.id, Journal.project_id).where(id_in(Journal.id, ids), Journal.is_private.is_(True))
            )
        }
        for journal_id in ids:
            self._journals[journal_id] = journal_id not in private or admin_reaches(self.user, private[journal_id])

    async def describe(
        self, graph: LinkGraph, root: NodeKey, nodes: list[NodeKey], *, count_attachments: bool = False
    ) -> None:
        """Fill in the nodes (in the order found) and edges of *graph* from its raw edges."""
        refs = await self._describe_nodes(set(nodes))
        await self.hubs.load([root])
        refs.update(await self.hubs.describe(nodes))
        for hub, degree in (await self.hubs.degrees(n for n in nodes if n[0] in HUB_TYPES)).items():
            if hub in refs:
                refs[hub].degree = degree
        if count_attachments:
            for item, count in (await attachment_counts(self.session, self.user, refs)).items():
                refs[item].attachments = count
        graph.root = refs.get(root)
        graph.nodes = [refs[n] for n in nodes if n != root and n in refs]
        graph.keys = {node.ref: key for key, node in refs.items()}
        await self._describe_edges(graph, refs)

    async def _describe_edges(self, graph: LinkGraph, refs: dict[NodeKey, LinkNode]) -> None:
        """Fill in display data and provenance for the edges whose endpoints are available."""
        if len(graph.raw_edges) > ENTITY_LINKS_MAX_EDGES:
            # The nearest edges come first (the walk's order): the cut drops the farthest.
            graph.raw_edges = graph.raw_edges[:ENTITY_LINKS_MAX_EDGES]
            graph.truncated = True
        journal_refs = await self._journal_refs({e.via_journal_id for e, _ in graph.raw_edges if e.via_journal_id})
        broken_projects = await self._project_keys({e.broken_project_id for e, _ in graph.raw_edges if e.broken_ref})
        root_ref = graph.root.ref if graph.root else None
        described: list[tuple[_RawEdge, LinkEdge]] = []
        for raw, adjacent in graph.raw_edges:
            source = refs.get(raw.source) if raw.source is not None else None
            target = _target_ref(raw, refs, broken_projects)
            if source is None or target is None:
                continue
            via, via_url = journal_refs.get(raw.via_journal_id, (None, None)) if raw.via_journal_id else (None, None)
            edge = _describe_edge(raw, source.ref, target, root_ref if adjacent else None, via, via_url)
            graph.edges.append(edge)
            described.append((raw, edge))
        await fill_provenance(self.session, self.user, described)
        graph.raw_edges = []

    async def _describe_nodes(self, nodes: set[NodeKey]) -> dict[NodeKey, LinkNode]:
        """The display data of the item *nodes*, by type; hubs are described by ``self.hubs``.

        Cached like the visibility answers: reads sharing this reader describe
        their common nodes (the root above all) once. Each read gets its own
        copies, since a read fills in counts and statuses of its own.
        """
        by_type: dict[str, set[Any]] = defaultdict(set)
        for node_type, node_id in nodes:
            by_type[node_type].add(node_id)
        for name, handler in ITEM_TYPES.items():
            ids = {
                i for i in by_type.get(name, ()) if not handler.needs_no_check(i) and (name, i) not in self._described
            }
            if not ids:
                continue
            found = await handler.describe(self.session, ids)
            for item_id in ids:
                self._described[(name, item_id)] = found.get((name, item_id))
        return {key: replace(node) for key in nodes if (node := self._described.get(key)) is not None}

    async def _journal_refs(self, ids: set[int | None]) -> dict[int, tuple[str, str]]:
        """``journal id -> (ref, url)``: ``ACME-12#3`` and the comment's anchor on the issue page."""
        wanted = {i for i in ids if i is not None}
        if not wanted:
            return {}
        out: dict[int, tuple[str, str]] = {}
        rows = await self.session.execute(
            select(
                Journal.id,
                Journal.sequence,
                Issue.project_key,
                Issue.sequence_number,
                Project.key,
                WikiPage.slug,
            )
            .outerjoin(Issue, Issue.id == Journal.issue_id)
            .outerjoin(WikiPage, WikiPage.id == Journal.wiki_page_id)
            .outerjoin(Wiki, Wiki.id == WikiPage.wiki_id)
            .outerjoin(Project, Project.id == Wiki.project_id)
            .where(id_in(Journal.id, wanted))
        )
        for journal_id, sequence, issue_project_key, issue_number, project_key, slug in rows:
            if slug is not None:
                out[journal_id] = (wiki_ref(project_key, slug, sequence), wiki_url(project_key, slug))
            else:
                url = f"{issue_url(issue_ref(issue_project_key, issue_number))}#journal-{journal_id}"
                out[journal_id] = (issue_ref(issue_project_key, issue_number, sequence), url)
        return out

    async def _project_keys(self, ids: set[int | None]) -> dict[int, str]:
        wanted = {i for i in ids if i is not None}
        if not wanted:
            return {}
        return {
            pid: key
            for pid, key in await self.session.execute(select(Project.id, Project.key).where(id_in(Project.id, wanted)))
        }


def _target_ref(raw: _RawEdge, refs: dict[NodeKey, LinkNode], broken_projects: dict[int, str]) -> str | None:
    if raw.target is not None:
        node = refs.get(raw.target)
        return node.ref if node else None
    if raw.broken_ref is not None:
        return raw.broken_ref.replace("{project}", broken_projects.get(raw.broken_project_id or 0, "?"))
    return None


def _describe_edge(
    raw: _RawEdge, source: str, target: str, root: str | None, via: str | None, via_url: str | None
) -> LinkEdge:
    direction = None
    if root is not None:
        direction = "out" if source == root else "in"
    return LinkEdge(
        source=source,
        target=target,
        kind=raw.kind,
        direction=direction,
        label=raw.label,
        relation_type=raw.relation_type,
        via=via,
        via_url=via_url,
        broken=raw.target is None,
        suggested=raw.suggested or raw.kind == KIND_SIMILAR,
        method=raw.method,
        passage=raw.passage,
        anchor=raw.anchor,
        excerpt=raw.excerpt,
        quote=raw.quote,
        imported=raw.imported,
        at=raw.at,
    )
