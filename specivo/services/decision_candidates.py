"""Decisions not recorded yet: the "Record as decision" rows of the Decisions page.

Design (wiki "Knowledge Meetings and Scheduling - Graph Improvements", heading
"8. Decision log", "Relation to what exists"): the typed link ``decided_in``
and the concept kind ``decision`` stay as they are; the Decisions page offers
to record a decision for each one that has none.

- **Typed links**: ``A decided_in B`` (the decision about A was made in B).
  It counts as recorded when a decision of the project was decided in B (B
  itself or one of its comments the reader may read) and is linked to A. Its row opens the form
  with B as the source, A to link as ``relates`` and A's title as the title.
  Only links whose two ends the reader may see are offered.
- **Extracted concepts** (only while the project extracts concepts, which
  needs a model: AI level 2): an extracted, not archived concept of kind
  ``decision`` the reader may see, with no decision of the same title. Its row
  opens the form with the name as the title and status ``proposed``.

Both are offered only to a reader who may record decisions.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from sqlalchemy import func, or_, select

from specivo.core.sql_ids import id_in
from specivo.models.decision import Decision, DecisionLink
from specivo.models.entity_link import KIND_TYPED_LINK, EntityLink
from specivo.models.journal import Journal
from specivo.services.concept_extraction import extraction_enabled
from specivo.services.decision_items import readable_notes
from specivo.services.entity_link_reader import GraphReader
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE, item_type

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.services.entity_link_model import LinkNode, NodeKey

#: The most rows of each kind the page offers.
CANDIDATES_MAX = 20
#: The typed links read to find them (the newest first).
_LINKS_READ = 200

KIND_TYPED = "decided_in"
KIND_CONCEPT = "concept"


@dataclass(frozen=True, slots=True)
class Candidate:
    kind: str
    title: str
    # decided_in: the item the decision is about and the item it was decided in.
    about: LinkNode | None
    decided_in: LinkNode | None
    form_url: str


def _form_url(project: Project, **params: str) -> str:
    return f"/projects/{project.key}/decisions/new/?" + urlencode({k: v for k, v in params.items() if v})


def _node(issue_id: int | None, page_id: int | None) -> NodeKey | None:
    if issue_id is not None:
        return (ISSUE, issue_id)
    if page_id is not None:
        return (WIKI_PAGE, page_id)
    return None


def _ids_of(nodes: set[NodeKey], node_type: str) -> set[int]:
    return {int(node_id) for kind, node_id in nodes if kind == node_type}


async def _recorded_pairs(
    session: AsyncSession, reader: User, project: Project, pairs: list[tuple[NodeKey, NodeKey]]
) -> set[tuple[NodeKey, NodeKey]]:
    """``(decided in, linked to)`` among *pairs* (``(about, decided in)``) that a decision of *project* records.

    Only the decisions whose source is one of the "decided in" items (or one
    of their comments) are read, and only their links to the "about" items,
    so the cost follows the pairs, not the project. A comment source counts
    only when *reader* may read the comment: a decision decided in a private
    comment they cannot read does not hide a pair from them.
    """
    places = {where for _about, where in pairs}
    abouts = {about for about, _where in pairs}
    issue_ids, page_ids = _ids_of(places, ISSUE), _ids_of(places, WIKI_PAGE)
    comments = select(Journal.id).where(or_(id_in(Journal.issue_id, issue_ids), id_in(Journal.wiki_page_id, page_ids)))
    rows = list(
        await session.execute(
            select(Decision.id, Decision.source_issue_id, Decision.source_wiki_page_id, Journal)
            .outerjoin(Journal, Journal.id == Decision.source_journal_id)
            .where(
                Decision.project_id == project.id,
                or_(
                    id_in(Decision.source_issue_id, issue_ids),
                    id_in(Decision.source_wiki_page_id, page_ids),
                    Decision.source_journal_id.in_(comments.scalar_subquery()),
                ),
            )
        )
    )
    readable = await readable_notes(session, reader, [row[3] for row in rows if row[3] is not None])
    sources: dict[int, NodeKey] = {}
    for decision_id, issue_id, page_id, journal in rows:
        if journal is not None and journal.id not in readable:
            continue
        node = _node(issue_id, page_id) or (_node(journal.issue_id, journal.wiki_page_id) if journal else None)
        if node is not None:
            sources[decision_id] = node
    if not sources:
        return set()
    recorded: set[tuple[NodeKey, NodeKey]] = set()
    for decision_id, issue_id, page_id in await session.execute(
        select(DecisionLink.decision_id, DecisionLink.target_issue_id, DecisionLink.target_wiki_page_id).where(
            id_in(DecisionLink.decision_id, sources),
            or_(
                id_in(DecisionLink.target_issue_id, _ids_of(abouts, ISSUE)),
                id_in(DecisionLink.target_wiki_page_id, _ids_of(abouts, WIKI_PAGE)),
            ),
        )
    ):
        target = _node(issue_id, page_id)
        if target is not None:
            recorded.add((sources[decision_id], target))
    return recorded


async def _described(session: AsyncSession, reader: User, nodes: set[NodeKey]) -> dict[NodeKey, LinkNode]:
    """The nodes among *nodes* the reader may see, described."""
    visibility = GraphReader(session, reader)
    await visibility.load(nodes)
    out: dict[NodeKey, LinkNode] = {}
    for node_type in (ISSUE, WIKI_PAGE):
        ids = {node_id for kind, node_id in nodes if kind == node_type and visibility.visible((kind, node_id))}
        if ids:
            out.update(await item_type(node_type).describe(session, ids))
    return out


async def _decided_in_pairs(session: AsyncSession, project: Project) -> list[tuple[NodeKey, NodeKey]]:
    """``(about, decided in)`` of the project's newest ``decided_in`` links whose two ends exist."""
    rows = await session.execute(
        select(
            EntityLink.source_issue_id,
            EntityLink.source_wiki_page_id,
            EntityLink.target_issue_id,
            EntityLink.target_wiki_page_id,
        )
        .where(
            EntityLink.kind == KIND_TYPED_LINK,
            EntityLink.link_type == "decided_in",
            EntityLink.source_project_id == project.id,
        )
        .order_by(EntityLink.id.desc())
        .limit(_LINKS_READ)
    )
    pairs: list[tuple[NodeKey, NodeKey]] = []
    for s_issue, s_page, t_issue, t_page in rows:
        about, where = _node(s_issue, s_page), _node(t_issue, t_page)
        if about is not None and where is not None:
            pairs.append((about, where))
    return pairs


async def typed_link_candidates(session: AsyncSession, reader: User, project: Project) -> list[Candidate]:
    """The ``decided_in`` links of *project* with no decision recorded for them (see the module docstring)."""
    pairs = await _decided_in_pairs(session, project)
    if not pairs:
        return []
    recorded = await _recorded_pairs(session, reader, project, pairs)
    open_pairs = [pair for pair in pairs if (pair[1], pair[0]) not in recorded]
    nodes = await _described(session, reader, {node for pair in open_pairs for node in pair})
    shown = [(nodes[a], nodes[w]) for a, w in open_pairs if a in nodes and w in nodes][:CANDIDATES_MAX]
    return [
        Candidate(KIND_TYPED, a.title, a, w, _form_url(project, source=w.ref, relates=a.ref, title=a.title))
        for a, w in shown
    ]


async def concept_candidates(session: AsyncSession, reader: User, project: Project) -> list[Candidate]:
    """Extracted ``decision`` concepts with no decision of the same title, while extraction is on."""
    if not extraction_enabled(project.settings):
        return []
    from specivo.services.glossary_service import GlossaryFilters, GlossaryService

    concepts, _total = await GlossaryService().page(
        session, reader, project, GlossaryFilters(curated=False, kind="decision"), limit=CANDIDATES_MAX * 2
    )
    if not concepts:
        return []
    titles = set(
        (
            await session.execute(
                select(func.lower(Decision.title)).where(
                    Decision.project_id == project.id,
                    func.lower(Decision.title).in_([c.name.lower() for c in concepts]),
                )
            )
        ).scalars()
    )
    out = [
        Candidate(KIND_CONCEPT, c.name, None, None, _form_url(project, title=c.name, status="proposed"))
        for c in concepts
        if c.name.lower() not in titles
    ]
    return out[:CANDIDATES_MAX]


async def candidates(session: AsyncSession, reader: User, project: Project) -> list[Candidate]:
    """Every "Record as decision" row of the page: typed links first, then extracted concepts."""
    return [
        *await typed_link_candidates(session, reader, project),
        *await concept_candidates(session, reader, project),
    ]
