"""What a reader is shown of glossary concepts: terms, mention counts, who curated them, and their mentions.

- ``mention_count`` counts the mentions the link graph reads (at or above the
  project's confidence threshold, not rejected) in sources the reader may
  see; an archived concept shows none.
- ``curation`` names who curated a concept as the link provenance does
  ("claude-code on behalf of alex", "build-bot (autonomous)"): the same
  names the reader may be shown of a link, from the same lookups.
- Mentions list only sources the reader may see, best confidence first.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from specivo.models.concept import ConceptMention, ConceptTerm, EntityConcept
from specivo.schemas.glossary import (
    CurationOut,
    GlossaryConceptOut,
    GlossaryMentionOut,
    MentionSourceOut,
    TermOut,
)
from specivo.services import link_provenance

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User


@dataclass(frozen=True, slots=True)
class _Curation:
    """A concept's curation in the shape ``link_provenance`` reads from a row with ``ProvenanceMixin``."""

    origin: str
    created_by_id: int | None
    created_via_api_key_id: int | None
    created_agent_session_id: int | None
    created_on_behalf_of_id: int | None
    created_autonomous: bool
    origin_detail: str | None = None
    confirmed_by_id: int | None = None
    confirmed_via_api_key_id: int | None = None
    confirmed_on_behalf_of_id: int | None = None
    confirmed_at: datetime | None = None
    confirmed_channel_unknown: bool = False

    @classmethod
    def of(cls, concept: EntityConcept) -> _Curation:
        return cls(
            origin=concept.curated_origin or "unknown",
            created_by_id=concept.curated_by_id,
            created_via_api_key_id=concept.curated_via_api_key_id,
            created_agent_session_id=concept.curated_agent_session_id,
            created_on_behalf_of_id=concept.curated_on_behalf_of_id,
            created_autonomous=concept.curated_autonomous,
        )


def concept_ref(project_key: str, normalized: str) -> str:
    return f"concept:{project_key}/{normalized}"


async def _terms_by_concept(session: AsyncSession, ids: list[int]) -> dict[int, list[TermOut]]:
    out: dict[int, list[TermOut]] = {concept_id: [] for concept_id in ids}
    rows = await session.execute(
        select(ConceptTerm)
        .where(ConceptTerm.concept_id.in_(ids))
        .order_by(ConceptTerm.concept_id, ConceptTerm.is_primary.desc(), ConceptTerm.id)
    )
    for term in rows.scalars():
        out[term.concept_id].append(TermOut(term=term.term, match_case=term.match_case, primary=term.is_primary))
    return out


async def _counts(session: AsyncSession, reader: User, project: Project, ids: list[int]) -> dict[int, int]:
    from specivo.services.entity_link_concepts import concept_degrees
    from specivo.services.entity_link_nodes import HubReader

    hubs = HubReader(session, reader)
    return await concept_degrees(hubs, ids, await hubs.wikis_readable({project.id}))


async def _curations(session: AsyncSession, reader: User, concepts: Sequence[EntityConcept]) -> dict[int, CurationOut]:
    curated = [c for c in concepts if c.curated_at is not None]
    shapes = await link_provenance.shapes_for(session, reader, [_Curation.of(c) for c in curated])
    out: dict[int, CurationOut] = {}
    for concept, shape in zip(curated, shapes, strict=True):
        agent = shape.get("agent")
        on_behalf_of = shape.get("on_behalf_of")
        out[concept.id] = CurationOut(
            origin=shape["origin"],
            by=shape.get("by"),
            agent=agent,
            on_behalf_of=on_behalf_of,
            autonomous=bool(shape.get("autonomous")),
            label=link_provenance.recorded_label(shape),
        )
    return out


async def concepts_out(
    session: AsyncSession, reader: User, project: Project, concepts: Sequence[EntityConcept]
) -> list[GlossaryConceptOut]:
    """The read shape of *concepts* of *project* for *reader*, in their order, in a few queries."""
    concepts = list(concepts)
    if not concepts:
        return []
    ids = [c.id for c in concepts]
    terms = await _terms_by_concept(session, ids)
    counts = await _counts(session, reader, project, ids)
    curations = await _curations(session, reader, concepts)
    return [
        GlossaryConceptOut(
            id=c.id,
            ref=concept_ref(project.key, c.normalized),
            name=c.name,
            kind=c.kind,
            description=c.description,
            curated=c.curated_at is not None,
            curated_at=c.curated_at,
            curation=curations.get(c.id),
            archived=c.archived_at is not None,
            archived_at=c.archived_at,
            terms=terms.get(c.id, []),
            mention_count=counts.get(c.id, 0),
            created_at=c.created_at,
            updated_at=c.updated_at,
        )
        for c in concepts
    ]


#: The source column of each kind of mention source, for :func:`mentions_page`'s ``source_type``.
_SOURCE_COLUMNS = {"issue": ConceptMention.source_issue_id, "wiki_page": ConceptMention.source_wiki_page_id}


def _narrowed(ids: Any, source_type: str | None, min_confidence: float | None) -> Any:
    """The ids of the ``select`` *ids*, of one kind of source and at or above *min_confidence* when given."""
    visible = ids.subquery()
    chosen = select(ConceptMention.id).where(ConceptMention.id.in_(select(visible.c.id)))
    if source_type is not None:
        chosen = chosen.where(_SOURCE_COLUMNS[source_type].is_not(None))
    if min_confidence is not None:
        chosen = chosen.where(ConceptMention.confidence >= min_confidence)
    return chosen.subquery()


async def _sources(session: AsyncSession, rows: list[ConceptMention]) -> dict[Any, Any]:
    """The issue and page nodes the mentions *rows* are found in, by their source key."""
    from specivo.services.entity_link_types import ISSUE, WIKI_PAGE, item_type

    nodes: dict[Any, Any] = {}
    for node_type, column in ((ISSUE, "source_issue_id"), (WIKI_PAGE, "source_wiki_page_id")):
        wanted = {getattr(m, column) for m in rows if getattr(m, column) is not None}
        if wanted:
            nodes.update(await item_type(node_type).describe(session, wanted))
    return nodes


async def mentions_page(
    session: AsyncSession,
    reader: User,
    concept: EntityConcept,
    *,
    offset: int = 0,
    limit: int = 25,
    source_type: str | None = None,
    min_confidence: float | None = None,
) -> tuple[list[GlossaryMentionOut], int]:
    """The mentions of *concept* in sources *reader* may see, best confidence first, and their total.

    *source_type* (``issue`` or ``wiki_page``) keeps one kind of source;
    *min_confidence* leaves out the suggestions below it (the glossary pages
    pass the project's threshold, so their rows add up to ``mention_count``).
    """
    from specivo.services.entity_link_concepts import visible_mention_ids
    from specivo.services.entity_link_nodes import HubReader

    ids = await visible_mention_ids(HubReader(session, reader), concept)
    if ids is None:
        return [], 0
    picked = _narrowed(ids, source_type, min_confidence)
    total = int(await session.scalar(select(func.count()).select_from(picked)) or 0)
    rows = list(
        (
            await session.execute(
                select(ConceptMention)
                .where(ConceptMention.id.in_(select(picked.c.id)))
                .order_by(ConceptMention.confidence.desc(), ConceptMention.id)
                .offset(offset)
                .limit(limit)
            )
        ).scalars()
    )
    nodes = await _sources(session, rows)
    shapes = await link_provenance.shapes_for(session, reader, rows)
    out: list[GlossaryMentionOut] = []
    for mention, shape in zip(rows, shapes, strict=True):
        node = nodes.get(mention.source)
        if node is None:  # pragma: no cover - the source was visible a moment ago
            continue
        out.append(
            GlossaryMentionOut(
                id=f"mention:{mention.id}",
                source=MentionSourceOut(type=mention.source[0], ref=node.ref, title=node.title, url=node.url),
                passage=mention.passage,
                confidence=mention.confidence,
                match_count=mention.match_count,
                provenance=shape,
            )
        )
    return out, total
