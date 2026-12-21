"""Concept nodes of the link graph: curated and extracted concepts, and the issues and pages that mention them.

A concept (``concept_extraction``) is a hub node, ref ``concept:KEY/<normalized
name>``, joined to each issue or wiki page that mentions it by an edge of kind
``mentions`` from the item to the concept. The edge's ``label`` is the model's
confidence (two decimals) and ``passage`` the excerpt it quoted. A mention
below the project's confidence threshold is a suggestion: ``suggested: true``,
and only read when suggestions are asked for, like the ``similar`` edges. A
mention a person rejected is never read: not as an edge, not for a concept's
visibility, not in its ``degree``.

Visibility
----------
A concept is never shown because of its project alone: it is visible only to a
reader who may see at least one source that mentions it, so a concept found
only in a private issue or a page of an unreadable wiki stays hidden. Only
sources that are still in the concept's project count (an issue moved away
stops counting at once, before the next run forgets it). While the project
has the extraction switched off, only curated concepts (glossary) and rule
mentions are shown; extracted concepts need it on. An archived concept is
never shown. A concept's ``degree`` counts the mentions at or above the
threshold in sources the reader may see.

A mention in a meeting's transcript passage (``glossary_passages``) counts
only for a reader who may open the meeting (``meeting_visibility``, which for
an agent means its person too): for a concept's visibility, its ``degree``
and its mention list. A concept mentioned only in a restricted meeting is
hidden from everyone else in the graph; the glossary still lists it when it
is curated, with no mention for them. Passages are not nodes of the graph
yet: no ``mentions`` edge is read from them.

The queries here are the concept half of ``entity_link_nodes.HubReader``.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from sqlalchemy import Float, Numeric, and_, case, cast, exists, false, func, literal, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import (
    CONCEPT_DEFAULT_CONFIDENCE_THRESHOLD,
    CONCEPT_MAX_CONFIDENCE_THRESHOLD,
    CONCEPT_MIN_CONFIDENCE_THRESHOLD,
)
from specivo.core.sql_ids import id_in
from specivo.core.time_window import TimeWindow
from specivo.models.concept import ConceptMention, EntityConcept
from specivo.models.issue import Issue
from specivo.models.meeting import Meeting
from specivo.models.project import Project
from specivo.models.provenance import ORIGIN_RULE
from specivo.models.wiki import Wiki, WikiPage

if TYPE_CHECKING:
    from sqlalchemy.sql.elements import ColumnElement

    from specivo.services.entity_link_model import LinkNode, NodeKey, _RawEdge
    from specivo.services.entity_link_nodes import HubReader

KIND_MENTIONS = "mentions"
NODE_CONCEPT = "concept"


def _extraction_on() -> ColumnElement[bool]:
    from specivo.services.concept_extraction import ENABLED_SETTING

    clause: ColumnElement[bool] = Project.settings[ENABLED_SETTING].as_boolean().is_(True)
    return clause


def _concept_shown() -> ColumnElement[bool]:
    """A concept the graph shows: not archived, and curated or of a project with the extraction on."""
    return and_(EntityConcept.archived_at.is_(None), or_(EntityConcept.curated_at.is_not(None), _extraction_on()))


def _enabled() -> ColumnElement[bool]:
    """A mention the graph reads: of a shown concept, or a rule's mention of a concept that is not archived."""
    return and_(
        EntityConcept.archived_at.is_(None),
        or_(EntityConcept.curated_at.is_not(None), ConceptMention.origin == ORIGIN_RULE, _extraction_on()),
    )


def _issue_join() -> Any:
    """Issue sources that are still in their concept's project."""
    return and_(Issue.id == ConceptMention.source_issue_id, Issue.project_id == EntityConcept.project_id)


def _page_join() -> Any:
    """Live wiki page sources of their concept's project's wiki."""
    return and_(WikiPage.id == ConceptMention.source_wiki_page_id, WikiPage.deleted_at.is_(None))


def _base(columns: Iterable[Any], rejected: bool) -> Any:
    """``select(columns)`` over the mentions with their concept and its project; rejected ones only if asked."""
    stmt = (
        select(*columns)
        .select_from(ConceptMention)
        .join(EntityConcept, EntityConcept.id == ConceptMention.concept_id)
        .join(Project, Project.id == EntityConcept.project_id)
    )
    return stmt if rejected else stmt.where(ConceptMention.rejected_at.is_(None))


def _mentions(columns: Iterable[Any], *, pages: bool, rejected: bool = False) -> Any:
    """``select(columns)`` over the mentions of enabled projects, joined to their issue or page source.

    A rejected mention is left out (it is kept only so the next run does not
    bring it back), unless *rejected* asks for it.
    """
    stmt = _base(columns, rejected)
    if pages:
        return (
            stmt.join(WikiPage, _page_join())
            .join(Wiki, Wiki.id == WikiPage.wiki_id)
            .where(Wiki.project_id == EntityConcept.project_id, _enabled())
        )
    return stmt.join(Issue, _issue_join()).where(_enabled())


def _passage_join() -> Any:
    """Transcript passage sources: the mention's meeting, in its concept's project."""
    return and_(Meeting.id == ConceptMention.source_meeting_id, Meeting.project_id == EntityConcept.project_id)


async def _passage_mentions(hubs: HubReader, columns: Iterable[Any]) -> Any:
    """``select(columns)`` over the mentions in passages of meetings the reader may open (not rejected)."""
    from specivo.services.meeting_visibility import visible_meetings_clause

    clause = await visible_meetings_clause(hubs.session, hubs.user)
    return _base(columns, False).join(Meeting, _passage_join()).where(_enabled(), clause)


def _edge(item: NodeKey, concept_id: int, mention_id: int, confidence: float, passage: str, threshold: float) -> Any:
    from specivo.services.entity_link_model import _RawEdge

    return _RawEdge(
        item,
        (NODE_CONCEPT, concept_id),
        KIND_MENTIONS,
        label=f"{confidence:.2f}",
        identity=(KIND_MENTIONS, mention_id),
        suggested=confidence < threshold,
        passage=passage,
    )


def _threshold(settings: dict[str, Any] | None) -> float:
    from specivo.services.concept_extraction import confidence_threshold

    return confidence_threshold(settings)


_EDGE_COLUMNS = (
    ConceptMention.id,
    ConceptMention.concept_id,
    ConceptMention.confidence,
    ConceptMention.passage,
    Project.settings,
)


async def item_concept_edges(session: AsyncSession, node: NodeKey, *, rejected: bool = False) -> list[_RawEdge]:
    """The ``mentions`` edges of one issue or page (any confidence; the reader drops suggestions not asked for).

    *rejected*: the rejected mentions too (confirming or rejecting one again finds it).
    """
    if node[0] == "issue":
        stmt = _mentions(_EDGE_COLUMNS, pages=False, rejected=rejected).where(ConceptMention.source_issue_id == node[1])
    elif node[0] == "wiki_page":
        stmt = _mentions(_EDGE_COLUMNS, pages=True, rejected=rejected).where(
            ConceptMention.source_wiki_page_id == node[1]
        )
    else:
        return []
    rows = await session.execute(stmt.order_by(ConceptMention.confidence.desc(), ConceptMention.id))
    return [
        _edge(node, concept_id, mention_id, confidence, passage, _threshold(settings))
        for mention_id, concept_id, confidence, passage, settings in rows
    ]


async def items_concept_edges(
    session: AsyncSession, issues: set[int], pages: set[int]
) -> dict[NodeKey, list[_RawEdge]]:
    """``item_concept_edges`` of many issues and pages: one query per item type, each item's edges in its order."""
    edges: dict[NodeKey, list[_RawEdge]] = {}
    for ids, node_type, pages_side in ((issues, "issue", False), (pages, "wiki_page", True)):
        if not ids:
            continue
        column = ConceptMention.source_wiki_page_id if pages_side else ConceptMention.source_issue_id
        stmt = _mentions((*_EDGE_COLUMNS, column), pages=pages_side).where(id_in(column, ids))
        rows = await session.execute(stmt.order_by(column, ConceptMention.confidence.desc(), ConceptMention.id))
        for mention_id, concept_id, confidence, passage, settings, item_id in rows:
            node: NodeKey = (node_type, item_id)
            edge = _edge(node, concept_id, mention_id, confidence, passage, _threshold(settings))
            edges.setdefault(node, []).append(edge)
    return edges


async def concept_edges_of(
    session: AsyncSession, issues: set[int], pages: set[int], limit: int, *, window: TimeWindow
) -> tuple[list[_RawEdge], bool]:
    """Confident ``mentions`` edges of many issues and pages (for path finding); and whether *limit* was hit."""
    edges: list[_RawEdge] = []
    hit = False
    columns = (*_EDGE_COLUMNS, ConceptMention.source_issue_id, ConceptMention.source_wiki_page_id)
    for ids, pages_side in ((issues, False), (pages, True)):
        if not ids:
            continue
        column = ConceptMention.source_wiki_page_id if pages_side else ConceptMention.source_issue_id
        rows = (
            await session.execute(
                _mentions(columns, pages=pages_side)
                .where(id_in(column, ids), window.clause(ConceptMention.created_at))
                .order_by(ConceptMention.id)
                .limit(limit)
            )
        ).all()
        hit = hit or len(rows) >= limit
        for mention_id, concept_id, confidence, passage, settings, issue_id, page_id in rows:
            item: NodeKey = ("issue", issue_id) if issue_id is not None else ("wiki_page", page_id)
            edge = _edge(item, concept_id, mention_id, confidence, passage, _threshold(settings))
            if not edge.suggested:
                edges.append(edge)
    return edges, hit


# ---------------------------------------------------------------------------
# HubReader helpers
# ---------------------------------------------------------------------------


async def concept_projects(session: AsyncSession, ids: Iterable[int]) -> dict[int, int]:
    """``concept id -> project id`` for the concepts of projects with the extraction on."""
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    rows = await session.execute(
        select(EntityConcept.id, EntityConcept.project_id)
        .join(Project, Project.id == EntityConcept.project_id)
        .where(EntityConcept.id.in_(wanted), _concept_shown())
    )
    return {concept_id: project_id for concept_id, project_id in rows}


async def visible_concepts(hubs: HubReader, ids: Iterable[int], wiki_projects: set[int]) -> set[int]:
    """The concepts among *ids* that at least one source the reader may see mentions.

    *wiki_projects*: the projects whose wiki the reader may read.
    """
    wanted = sorted(set(ids))
    if not wanted:
        return set()
    clause = await hubs.issue_clause()
    by_issue = _mentions([ConceptMention.concept_id], pages=False).where(ConceptMention.concept_id.in_(wanted))
    if clause is not None:
        by_issue = by_issue.where(clause)
    visible = set((await hubs.session.execute(by_issue.distinct())).scalars())
    rest = [i for i in wanted if i not in visible]
    if rest and wiki_projects:
        by_page = _mentions([ConceptMention.concept_id], pages=True).where(
            ConceptMention.concept_id.in_(rest), id_in(EntityConcept.project_id, wiki_projects)
        )
        visible |= set((await hubs.session.execute(by_page.distinct())).scalars())
    rest = [i for i in wanted if i not in visible]
    if rest:
        by_passage = (await _passage_mentions(hubs, [ConceptMention.concept_id])).where(
            ConceptMention.concept_id.in_(rest)
        )
        visible |= set((await hubs.session.execute(by_passage.distinct())).scalars())
    return visible


async def concept_member_edges(hubs: HubReader, concept: NodeKey, cap: int, *, wiki_readable: bool) -> list[_RawEdge]:
    """The visible issues and pages that mention *concept*, best confidence first, at most *cap* of each."""
    columns = (*_EDGE_COLUMNS, ConceptMention.source_issue_id, ConceptMention.source_wiki_page_id)
    clause = await hubs.issue_clause()
    by_issue = _mentions(columns, pages=False).where(ConceptMention.concept_id == concept[1])
    if clause is not None:
        by_issue = by_issue.where(clause)
    statements = [by_issue]
    if wiki_readable:
        statements.append(_mentions(columns, pages=True).where(ConceptMention.concept_id == concept[1]))
    edges: list[_RawEdge] = []
    for stmt in statements:
        stmt = stmt.where(hubs.window.clause(ConceptMention.created_at))
        rows = await hubs.session.execute(stmt.order_by(ConceptMention.confidence.desc(), ConceptMention.id).limit(cap))
        for mention_id, concept_id, confidence, passage, settings, issue_id, page_id in rows:
            item: NodeKey = ("issue", issue_id) if issue_id is not None else ("wiki_page", page_id)
            edges.append(_edge(item, concept_id, mention_id, confidence, passage, _threshold(settings)))
    return edges


def threshold_clause() -> ColumnElement[float]:
    """The project's confidence threshold in SQL, as ``concept_extraction.confidence_threshold`` reads it."""
    from specivo.services.concept_extraction import THRESHOLD_SETTING

    raw = Project.settings[THRESHOLD_SETTING]
    # Clamped as numeric, so a number too large for a float clamps instead of failing the query.
    bounded = func.least(
        func.greatest(cast(raw.astext, Numeric), literal(CONCEPT_MIN_CONFIDENCE_THRESHOLD, Numeric)),
        literal(CONCEPT_MAX_CONFIDENCE_THRESHOLD, Numeric),
    )
    clamped = cast(bounded, Float)
    return case(
        (func.jsonb_typeof(raw) == "number", clamped), else_=literal(CONCEPT_DEFAULT_CONFIDENCE_THRESHOLD, Float)
    )


async def concept_degrees(hubs: HubReader, ids: list[int], wiki_projects: set[int]) -> dict[int, int]:
    """Mentions at or above the threshold, in sources the reader may see, per concept.

    One query: the three sources' mentions at or above their project's
    threshold, counted per concept in SQL.
    """
    counts: dict[int, int] = dict.fromkeys(ids, 0)
    if not ids:
        return counts
    clause = await hubs.issue_clause()
    columns = (ConceptMention.concept_id,)
    confident = ConceptMention.confidence >= threshold_clause()
    by_issue = _mentions(columns, pages=False).where(id_in(ConceptMention.concept_id, ids), confident)
    if clause is not None:
        by_issue = by_issue.where(clause)
    statements = [by_issue]
    if wiki_projects:
        statements.append(
            _mentions(columns, pages=True).where(
                id_in(ConceptMention.concept_id, ids), id_in(EntityConcept.project_id, wiki_projects), confident
            )
        )
    statements.append((await _passage_mentions(hubs, columns)).where(id_in(ConceptMention.concept_id, ids), confident))
    # A mention has one source, so UNION ALL counts each once.
    mentions = union_all(*statements).subquery()
    grouped = select(mentions.c.concept_id, func.count()).group_by(mentions.c.concept_id)
    for concept_id, count in await hubs.session.execute(grouped):
        counts[concept_id] = int(count)
    return counts


async def describe_concepts(session: AsyncSession, ids: list[int], keys: dict[int, str]) -> dict[NodeKey, LinkNode]:
    """``concept:KEY/<normalized>`` nodes: the name as title, the kind as status."""
    from specivo.services.entity_link_model import LinkNode

    out: dict[NodeKey, LinkNode] = {}
    if not ids:
        return out
    for concept_id, name, normalized, kind, project_id in await session.execute(
        select(
            EntityConcept.id, EntityConcept.name, EntityConcept.normalized, EntityConcept.kind, EntityConcept.project_id
        ).where(EntityConcept.id.in_(ids))
    ):
        key = keys.get(project_id)
        if key is None:
            continue
        out[(NODE_CONCEPT, concept_id)] = LinkNode(f"concept:{key}/{normalized}", NODE_CONCEPT, name, kind, None, key)
    return out


async def resolve_concept(session: AsyncSession, project: Project, name: str) -> int | None:
    """The id of the concept *name* (normalised the way extraction does) in *project*, if any.

    Any of the concept's terms resolves it: ``concept:ACME/sso`` finds the
    curated "Single sign-on" that has the alias "SSO". Every concept has its
    name as its primary term (extraction stores both under the glossary lock),
    so the terms are the only place to look.
    """
    from specivo.models.concept import ConceptTerm
    from specivo.services.concept_extraction import normalize_name

    normalized = normalize_name(name)
    if normalized is None:
        return None
    found = await session.scalar(
        select(ConceptTerm.concept_id).where(ConceptTerm.project_id == project.id, ConceptTerm.normalized == normalized)
    )
    return None if found is None else int(found)


# ---------------------------------------------------------------------------
# The glossary's reader rule
# ---------------------------------------------------------------------------


async def seen_through_mention_clause(hubs: HubReader, project_id: int) -> ColumnElement[bool]:
    """Concepts of *project_id* with a mention (not rejected, any confidence) in a source the reader may see.

    Correlated on ``EntityConcept``: the glossary list uses it to show an
    extracted concept only to a reader who may see where it was found.
    """
    parts: list[ColumnElement[bool]] = []
    if await hubs.issues_readable(project_id):
        by_issue = (
            select(ConceptMention.id)
            .join(Issue, _issue_join())
            .where(ConceptMention.concept_id == EntityConcept.id, ConceptMention.rejected_at.is_(None))
        )
        clause = await hubs.issue_clause()
        if clause is not None:
            by_issue = by_issue.where(clause)
        parts.append(exists(by_issue))
    if await hubs.wiki_readable(project_id):
        by_page = (
            select(ConceptMention.id)
            .join(WikiPage, _page_join())
            .join(Wiki, Wiki.id == WikiPage.wiki_id)
            .where(
                ConceptMention.concept_id == EntityConcept.id,
                ConceptMention.rejected_at.is_(None),
                Wiki.project_id == EntityConcept.project_id,
            )
        )
        parts.append(exists(by_page))
    from specivo.services.meeting_visibility import visible_meetings_clause

    by_passage = (
        select(ConceptMention.id)
        .join(Meeting, _passage_join())
        .where(
            ConceptMention.concept_id == EntityConcept.id,
            ConceptMention.rejected_at.is_(None),
            await visible_meetings_clause(hubs.session, hubs.user),
        )
    )
    parts.append(exists(by_passage))
    return or_(false(), *parts)


async def visible_mention_ids(hubs: HubReader, concept: EntityConcept) -> Any:
    """A ``select`` of the ids of *concept*'s mentions the reader may see (issues, pages, passages)."""
    statements = []
    if await hubs.issues_readable(concept.project_id):
        by_issue = _mentions([ConceptMention.id], pages=False).where(ConceptMention.concept_id == concept.id)
        clause = await hubs.issue_clause()
        statements.append(by_issue.where(clause) if clause is not None else by_issue)
    if await hubs.wiki_readable(concept.project_id):
        statements.append(_mentions([ConceptMention.id], pages=True).where(ConceptMention.concept_id == concept.id))
    statements.append(
        (await _passage_mentions(hubs, [ConceptMention.id])).where(ConceptMention.concept_id == concept.id)
    )
    return statements[0] if len(statements) == 1 else statements[0].union_all(*statements[1:])
