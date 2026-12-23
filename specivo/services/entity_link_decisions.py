"""Decisions in the link graph: the edges between a decision and the issues, pages and decisions it names.

A decision of the decision log (``specivo.models.decision``) is a node of type
``decision`` (``entity_link_types.DecisionType``: ``decision:ACME/12``, its
title and status). Three edge kinds reach it, all drawn **from** the decision:

- ``decision_link``: a row of ``decision_links``, from the decision to the
  issue that implements it, the page that documents it or an item related to
  it; the label is the link type (``implemented_by``, ``documented_in``,
  ``relates``). Id ``decision_link:<row id>``, provenance from that row.
- ``decided_in``: from the decision to where it was decided: its source issue
  or page, or, for a comment, the comment's issue or page with ``via`` naming
  the comment, or its source meeting (only for a reader who may open it;
  with an excerpt source, the edge cites it like a passage link:
  ``anchor``, ``excerpt`` and ``quote``, ``entity_link_meetings``). Id
  ``decided_in:<decision id>``, provenance from the decision row (whoever
  recorded the decision also named its source).
- ``supersedes``: from the newer decision to the one it superseded. Read live
  from ``decisions.superseded_by_id``, like a parent link: no id, no
  provenance.

Directions
----------
An issue, a page or a meeting reads its decision edges whatever the
direction, as an issue reads its relations: they belong to both ends. A decision reads its links,
its source and the decisions it superseded going ``out``, and the decision
that superseded it coming ``in``.

Visibility before every limit
-----------------------------
Each read is one query per kind for the whole frontier, and each query keeps
in SQL, before its ``LIMIT``, only what the reader may see: decisions of
projects whose decisions the reader may read (``decision_access``: view
issues or read the wiki there), meetings the reader may open
(``meeting_visibility``), issues the reader may see
(``IssueService.visible_issues_clause``), live pages of wikis the reader may
read, and, for anyone but an administrator, no private comment. A hidden
decision, source or target therefore takes no place under the cap, exactly
like one that does not exist. For an administrator the project rule is
only the module gates within their key's project limit
(:class:`ReadableProjects`): no project list is read or bound. The reader's own filter
(``entity_link_reader.GraphReader``) then checks every end again. Every edge
carries its time (``at``), read with it, and a read's time window bounds the
rows in SQL too (``entity_link_time``): a link's ``created_at``, for a
``decided_in`` edge the decision's, for a ``supersedes`` edge the newer
decision's. A supersession keeps no time of its own, so an ``as_of`` read
leaves ``supersedes`` out; a decision's source and status are shown as they
are now (neither keeps a history).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, false, func, or_, select, true
from sqlalchemy.orm import aliased

from specivo.core.sql_ids import id_in
from specivo.models.decision import Decision, DecisionLink
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.project import EnabledModule
from specivo.models.wiki import Wiki, WikiPage
from specivo.services.api_key_scope import acts_as_admin, current_project_scope, scope_clause
from specivo.services.entity_link_model import NodeKey, _RawEdge
from specivo.services.entity_link_types import DECISION, ISSUE, MEETING, WIKI_PAGE
from specivo.services.permission_catalogue import permission_module
from specivo.services.permission_service import Permission

if TYPE_CHECKING:
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.core.time_window import TimeWindow
    from specivo.services.entity_link_meetings import MeetingEdges
    from specivo.services.entity_link_nodes import HubReader

KIND_DECISION_LINK = "decision_link"
KIND_DECIDED_IN = "decided_in"
KIND_SUPERSEDES = "supersedes"
DECISION_KINDS = frozenset({KIND_DECISION_LINK, KIND_DECIDED_IN, KIND_SUPERSEDES})

#: The first part of each kind's raw identity, which ``link_provenance`` turns into the edge id.
IDENTITY_DECISION_LINK = "decision_link"
IDENTITY_DECIDED_IN = "decided_in"
IDENTITY_SUPERSEDES = "supersedes"


@dataclass(frozen=True, slots=True)
class _Frontier:
    """What one read starts from: issues, pages and meetings (either direction), decisions read out of and into."""

    issues: set[int] = field(default_factory=set)
    pages: set[int] = field(default_factory=set)
    out: set[int] = field(default_factory=set)
    into: set[int] = field(default_factory=set)
    meetings: set[int] = field(default_factory=set)

    @classmethod
    def of(cls, nodes: Iterable[NodeKey], direction: str) -> _Frontier:
        by_type: dict[str, set[int]] = {ISSUE: set(), WIKI_PAGE: set(), DECISION: set(), MEETING: set()}
        for node_type, node_id in nodes:
            if node_type in by_type:
                by_type[node_type].add(node_id)
        decisions = by_type[DECISION]
        return cls(
            by_type[ISSUE],
            by_type[WIKI_PAGE],
            decisions if direction in ("out", "both") else set(),
            decisions if direction in ("in", "both") else set(),
            by_type[MEETING],
        )

    def reads(self, kind: str) -> bool:
        """Whether a read of *kind* can find anything: ``supersedes`` joins decisions only."""
        if kind == KIND_SUPERSEDES:
            return bool(self.out or self.into)
        if kind == KIND_DECIDED_IN:
            return bool(self.issues or self.pages or self.out or self.meetings)
        return bool(self.issues or self.pages or self.out)


@dataclass(frozen=True, slots=True)
class ReadableProjects:
    """The projects a reader may read something in, as a SQL predicate on a project column.

    For anyone but an administrator, the ids of those projects
    (``projects_granting``, read once over the reader's own and the public
    projects). For an administrator (``acts_as_admin``) no project list at
    all: only the module gates (*modules*: a project with one of them on),
    within the API key's project limit (``scope_clause``), which is what
    ``projects_granting(..., module=True)`` grants an administrator. So an
    administrator's read never loads every project nor binds every id.
    """

    ids: frozenset[int] | None = None
    modules: tuple[str, ...] = ()

    @classmethod
    def gated(cls, *permissions: Permission) -> ReadableProjects:
        """An administrator's: the projects with the module of one of *permissions* on, within the key's limit.

        Every permission must depend on a module: one that does not would be
        granted by ``projects_granting`` without a gate, which this rule
        cannot express, so it is refused rather than silently dropped.
        """
        modules: set[str] = set()
        for permission in permissions:
            module = permission_module(str(permission))
            if module is None:
                raise ValueError(f"Permission {permission} depends on no project module")
            modules.add(module)
        return cls(modules=tuple(sorted(modules)))

    @property
    def empty(self) -> bool:
        """Whether no project can qualify, known without a query (no id, or a key limited to nothing)."""
        if self.ids is not None:
            return not self.ids
        scope = current_project_scope()
        return scope is not None and not scope.project_ids

    def clause(self, project_id: Any) -> ColumnElement[bool]:
        """*project_id* (a column) names one of these projects."""
        if self.ids is not None:
            return id_in(project_id, self.ids) if self.ids else false()
        gate = project_id.in_(select(EnabledModule.project_id).where(EnabledModule.name.in_(self.modules)))
        key_limit = scope_clause(project_id)
        return gate if key_limit is None else and_(key_limit, gate)


class DecisionEdges:
    """The decision edges one reader may see, read in batches; the decision half of ``GraphReader``.

    Holds the reader's project answers once per read (which projects'
    decisions, issues and wikis they may read, :class:`ReadableProjects`); the
    issue visibility predicate and the read's window come from the reader's
    ``HubReader``.
    """

    def __init__(self, hubs: HubReader) -> None:
        self.hubs = hubs
        self._decision_projects = ReadableProjects(frozenset())
        self._wiki_projects = ReadableProjects(frozenset())
        self._issue_projects = ReadableProjects(frozenset())
        self._loaded = False
        self.meeting_edges: MeetingEdges | None = None

    async def _load(self) -> None:
        """The reader's projects, read once: for an administrator, the module gates alone (no query)."""
        if self._loaded:
            return
        self._loaded = True
        if acts_as_admin(self.hubs.user):
            self._issue_projects = ReadableProjects.gated(Permission.VIEW_ISSUES)
            self._wiki_projects = ReadableProjects.gated(Permission.VIEW_WIKI)
            self._decision_projects = ReadableProjects.gated(Permission.VIEW_ISSUES, Permission.VIEW_WIKI)
            return
        from specivo.services.decision_access import candidate_projects
        from specivo.services.permission_service import projects_granting

        session, user = self.hubs.session, self.hubs.user
        candidates = await candidate_projects(session, user)
        issues = await projects_granting(session, user, candidates, Permission.VIEW_ISSUES, module=True)
        wikis = await projects_granting(session, user, candidates, Permission.VIEW_WIKI, module=True)
        # The decision log's read rule (``decision_access.readable_project_ids``): issues or the wiki.
        self._issue_projects = ReadableProjects(frozenset(issues))
        self._wiki_projects = ReadableProjects(frozenset(wikis))
        self._decision_projects = ReadableProjects(frozenset(issues | wikis))

    # -- what the reader may see, as SQL ------------------------------------------

    def _decision_ok(self, project_id: Any) -> ColumnElement[bool]:
        return self._decision_projects.clause(project_id)

    async def _issue_ok(self, issue_id: Any) -> ColumnElement[bool]:
        clause = await self.hubs.issue_clause()
        return true() if clause is None else issue_id.in_(select(Issue.id).where(clause))

    def _page_ok(self, page_id: Any) -> ColumnElement[bool]:
        if self._wiki_projects.empty:
            return false()
        live = (
            select(WikiPage.id)
            .join(Wiki, Wiki.id == WikiPage.wiki_id)
            .where(WikiPage.deleted_at.is_(None), self._wiki_projects.clause(Wiki.project_id))
        )
        clause: ColumnElement[bool] = page_id.in_(live)
        return clause

    async def item_clause(self, issue_id: Any, page_id: Any) -> ColumnElement[bool]:
        """An issue or live page end the reader may see, for another batched reader (the meetings')."""
        await self._load()
        return await self._item_ok(issue_id, page_id)

    async def issue_clause(self, issue_id: Any) -> ColumnElement[bool]:
        """*issue_id* (a column) names an issue the reader may see, for another batched reader (paths')."""
        return await self._issue_ok(issue_id)

    async def page_clause(self, page_id: Any) -> ColumnElement[bool]:
        """*page_id* (a column) names a live page of a wiki the reader may read (module on)."""
        await self._load()
        return self._page_ok(page_id)

    async def readable_wikis(self) -> ReadableProjects:
        """The projects whose wiki the reader may read (``view_wiki``, module on), for another batched reader."""
        await self._load()
        return self._wiki_projects

    async def readable_issues(self) -> ReadableProjects:
        """The projects whose issues the reader may view (``view_issues``, module on), for another batched reader."""
        await self._load()
        return self._issue_projects

    def note_clause(self, journal: Any) -> ColumnElement[bool]:
        """No comment (*journal*'s id is NULL in an outer join), or one the reader may read."""
        return self._note_ok(journal)

    async def _item_ok(self, issue_id: Any, page_id: Any) -> ColumnElement[bool]:
        """An issue or page end the reader may see (exactly one of the two columns is set)."""
        return or_(
            issue_id.is_not(None) & await self._issue_ok(issue_id),
            page_id.is_not(None) & self._page_ok(page_id),
        )

    def _note_ok(self, journal: Any) -> ColumnElement[bool]:
        """No comment, or one the reader may read: private notes are for administrators only (as on the graph)."""
        public = or_(journal.id.is_(None), journal.is_private.is_(False))
        if not acts_as_admin(self.hubs.user):
            return public
        # An administrator, within their key's projects (``admin_reaches``, as the reader checks it again).
        key_limit = scope_clause(journal.project_id)
        return true() if key_limit is None else or_(public, key_limit)

    # -- reads ----------------------------------------------------------------------

    async def edges(
        self, nodes: Iterable[NodeKey], direction: str, kinds: frozenset[str], limit: int
    ) -> tuple[list[_RawEdge], bool]:
        """The decision edges of the issues, pages and decisions among *nodes*; whether a query reached *limit*.

        One query per kind in *kinds*, each holding at most *limit* rows the
        reader may see (see the module docstring for the directions).
        """
        ends = _Frontier.of(nodes, direction)
        wanted = kinds - self._timeless()
        reads = [read for kind, read in self._reads().items() if kind in wanted and ends.reads(kind)]
        if not reads:
            return [], False
        await self._load()
        if self._decision_projects.empty:
            return [], False
        edges: list[_RawEdge] = []
        hit = False
        for read in reads:
            found, capped = await read(ends, self.hubs.window, limit)
            edges.extend(found)
            hit = hit or capped
        return edges, hit

    def _timeless(self) -> frozenset[str]:
        """Kinds left out of an ``as_of`` read: a supersession keeps no time of its own, so it cannot be dated."""
        return frozenset({KIND_SUPERSEDES}) if self.hubs.window.as_of is not None else frozenset()

    def _reads(self) -> dict[str, Callable[[_Frontier, TimeWindow, int], Awaitable[tuple[list[_RawEdge], bool]]]]:
        return {KIND_DECISION_LINK: self._links, KIND_DECIDED_IN: self._sources, KIND_SUPERSEDES: self._supersessions}

    async def _links(self, ends: _Frontier, window: TimeWindow, limit: int) -> tuple[list[_RawEdge], bool]:
        stmt = (
            select(
                DecisionLink.id,
                DecisionLink.decision_id,
                DecisionLink.link_type,
                DecisionLink.target_issue_id,
                DecisionLink.target_wiki_page_id,
                DecisionLink.created_at,
            )
            .join(Decision, Decision.id == DecisionLink.decision_id)
            .where(
                or_(
                    DecisionLink.target_issue_id.in_(ends.issues),
                    DecisionLink.target_wiki_page_id.in_(ends.pages),
                    DecisionLink.decision_id.in_(ends.out),
                ),
                self._decision_ok(Decision.project_id),
                await self._item_ok(DecisionLink.target_issue_id, DecisionLink.target_wiki_page_id),
                window.clause(DecisionLink.created_at),
            )
            .order_by(DecisionLink.id)
            .limit(limit)
        )
        rows = (await self.hubs.session.execute(stmt)).all()
        edges = [
            _RawEdge(
                (DECISION, decision_id),
                (ISSUE, issue_id) if issue_id is not None else (WIKI_PAGE, page_id),
                KIND_DECISION_LINK,
                label=link_type,
                identity=(IDENTITY_DECISION_LINK, link_id),
                at=created_at,
            )
            for link_id, decision_id, link_type, issue_id, page_id, created_at in rows
        ]
        return edges, len(rows) >= limit

    async def _sources(self, ends: _Frontier, window: TimeWindow, limit: int) -> tuple[list[_RawEdge], bool]:
        note = aliased(Journal)
        source_issue = func.coalesce(Decision.source_issue_id, note.issue_id)
        source_page = func.coalesce(Decision.source_wiki_page_id, note.wiki_page_id)
        meeting = Decision.source_meeting_id
        stmt = (
            select(
                Decision.id,
                source_issue,
                source_page,
                meeting,
                Decision.source_excerpt_id,
                Decision.source_journal_id,
                Decision.created_at,
            )
            .outerjoin(note, note.id == Decision.source_journal_id)
            .where(
                # Each column on its own, so the indexes serve the frontier; the coalesced ends are checked below.
                or_(
                    Decision.source_issue_id.in_(ends.issues),
                    note.issue_id.in_(ends.issues),
                    Decision.source_wiki_page_id.in_(ends.pages),
                    note.wiki_page_id.in_(ends.pages),
                    meeting.in_(ends.meetings),
                    Decision.id.in_(ends.out),
                ),
                self._decision_ok(Decision.project_id),
                or_(
                    await self._item_ok(source_issue, source_page),
                    meeting.is_not(None) & await self._meetings().visible_meeting(meeting),
                ),
                self._note_ok(note),
                window.clause(Decision.created_at),
            )
            .order_by(Decision.id)
            .limit(limit)
        )
        rows = (await self.hubs.session.execute(stmt)).all()
        edges = [
            _RawEdge(
                (DECISION, decision_id),
                _source_node(item_issue, item_page, meeting_id),
                KIND_DECIDED_IN,
                via_journal_id=journal_id,
                identity=(IDENTITY_DECIDED_IN, decision_id),
                at=created_at,
                excerpt_id=excerpt_id if meeting_id is not None else None,
            )
            for decision_id, item_issue, item_page, meeting_id, excerpt_id, journal_id, created_at in rows
        ]
        from specivo.services.entity_link_meetings import cite_excerpts

        return await cite_excerpts(self.hubs.session, edges), len(rows) >= limit

    def _meetings(self) -> MeetingEdges:
        """The reader's meeting rule (``entity_link_meetings``), made on first use."""
        if self.meeting_edges is None:
            from specivo.services.entity_link_meetings import MeetingEdges

            self.meeting_edges = MeetingEdges(self)
        return self.meeting_edges

    async def _supersessions(self, ends: _Frontier, window: TimeWindow, limit: int) -> tuple[list[_RawEdge], bool]:
        newer = aliased(Decision)
        stmt = (
            select(Decision.id, Decision.superseded_by_id, newer.created_at)
            .join(newer, newer.id == Decision.superseded_by_id)
            .where(
                or_(Decision.superseded_by_id.in_(ends.out), Decision.id.in_(ends.into)),
                self._decision_ok(Decision.project_id),
                self._decision_ok(newer.project_id),
                window.clause(newer.created_at),
            )
            .order_by(Decision.id)
            .limit(limit)
        )
        rows = (await self.hubs.session.execute(stmt)).all()
        edges = [
            _RawEdge(
                (DECISION, newer_id),
                (DECISION, old_id),
                KIND_SUPERSEDES,
                identity=(IDENTITY_SUPERSEDES, old_id),
                at=created_at,
            )
            for old_id, newer_id, created_at in rows
        ]
        return edges, len(rows) >= limit


def _source_node(issue_id: int | None, page_id: int | None, meeting_id: int | None) -> NodeKey:
    """Where a decision was decided: its issue (or comment's issue), page (or comment's page), or meeting."""
    if issue_id is not None:
        return (ISSUE, issue_id)
    if page_id is not None:
        return (WIKI_PAGE, page_id)
    return (MEETING, meeting_id)


async def frontier_decision_edges(
    decisions: DecisionEdges, nodes: Iterable[NodeKey], direction: str, kinds: frozenset[str], cap: int
) -> list[_RawEdge]:
    """The decision edges of a walk's frontier; a capped read marks the walk truncated (``HubReader.capped``)."""
    edges, hit = await decisions.edges(nodes, direction, kinds, cap)
    decisions.hubs.capped = decisions.hubs.capped or hit
    return edges
