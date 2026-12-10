"""Storing what extraction found: each found name resolved to a concept, new concepts added with their term.

A found name is resolved through ``concept_terms`` first, so a name that is a
curated concept's name or alias (the glossary) attaches to that concept. A
name no concept has becomes a new extracted concept with its primary term,
while the project is under ``CONCEPT_EXTRACTION_MAX_PER_PROJECT``.

Extraction stores a source under the project's glossary lock
(:func:`lock_project`), which the glossary service's writes (merge included)
take first, so a merge or a take-over never deletes a concept between the
moment a name is resolved and the moment its mention is inserted. Rule
matching (``glossary_matching``, ``glossary_passages``) takes it too, before
it reads the terms.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, exists, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from specivo.core.constants import CONCEPT_EXTRACTION_MAX_PER_PROJECT
from specivo.core.lock_namespaces import LockNamespace
from specivo.models.concept import (
    SOURCE_STATUS_DONE,
    SOURCE_STATUS_REJECTED,
    ConceptExtractionSource,
    ConceptMention,
    ConceptTerm,
    EntityConcept,
)
from specivo.models.provenance import ORIGIN_RULE

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.services.concept_extraction import ExtractedConcept
    from specivo.services.provenance import Stamp

logger = logging.getLogger("specivo.services.concept_extraction")

#: A source of an extracted mention: ``("issue", id)`` or ``("wiki_page", id)``.
Item = tuple[str, int]

#: The advisory lock class of a project's glossary (with the project id as the second key).
_GLOSSARY_LOCK = int(LockNamespace.GLOSSARY)


async def lock_project(session: AsyncSession, project_id: int) -> None:
    """Serialise the glossary writes and extraction stores of one project until the transaction ends.

    Take it before any lock on concepts, terms or mentions in the transaction,
    as every caller does, so two holders never wait on each other.
    """
    await session.execute(select(func.pg_advisory_xact_lock(_GLOSSARY_LOCK, project_id)))


async def _resolved_terms(session: AsyncSession, project_id: int, names: list[str]) -> dict[str, int]:
    """``normalized -> concept id`` for the names that are a term (a name or an alias) of a concept of the project."""
    if not names:
        return {}
    rows = await session.execute(
        select(ConceptTerm.normalized, ConceptTerm.concept_id).where(
            ConceptTerm.project_id == project_id, ConceptTerm.normalized.in_(names)
        )
    )
    return {normalized: concept_id for normalized, concept_id in rows}


async def _add_concepts(session: AsyncSession, project_id: int, new: Sequence[ExtractedConcept]) -> None:
    """Insert *new* extracted concepts with their primary terms, while the project is under its concept cap."""
    total = await session.scalar(
        select(func.count()).select_from(EntityConcept).where(EntityConcept.project_id == project_id)
    )
    room = max(0, CONCEPT_EXTRACTION_MAX_PER_PROJECT - int(total or 0))
    if room < len(new):
        logger.warning("Project %d reached its concept limit; %d new concept(s) left out", project_id, len(new))
    rows = [{"project_id": project_id, "name": c.name, "normalized": c.normalized, "kind": c.kind} for c in new[:room]]
    if not rows:
        return
    await session.execute(
        pg_insert(EntityConcept).values(rows).on_conflict_do_nothing(index_elements=["project_id", "normalized"])
    )
    added = await session.execute(
        select(EntityConcept.id, EntityConcept.name, EntityConcept.normalized).where(
            EntityConcept.project_id == project_id,
            EntityConcept.normalized.in_([r["normalized"] for r in rows]),
        )
    )
    terms = [
        {"concept_id": concept_id, "project_id": project_id, "term": name, "normalized": normalized, "is_primary": True}
        for concept_id, name, normalized in added
    ]
    if terms:
        # A term that is already someone's stays theirs; the concept then has no mention and is dropped.
        await session.execute(pg_insert(ConceptTerm).values(terms).on_conflict_do_nothing())


async def concept_ids(session: AsyncSession, project_id: int, found: Sequence[ExtractedConcept]) -> dict[str, int]:
    """The id of each found concept, adding the new ones while the project is under its concept cap.

    A found name is resolved through ``concept_terms`` first, so a name that
    is a curated concept's name or alias attaches to that concept.
    """
    if not found:
        return {}
    ids = await _resolved_terms(session, project_id, [c.normalized for c in found])
    new = [c for c in found if c.normalized not in ids]
    if new:
        await _add_concepts(session, project_id, new)
        ids.update(await _resolved_terms(session, project_id, [c.normalized for c in new]))
    return ids


def surest_per_concept(ids: dict[str, int], found: Sequence[ExtractedConcept]) -> dict[int, ExtractedConcept]:
    """One found item per concept: two names of one concept (a name and its alias) in a source give one mention."""
    best: dict[int, ExtractedConcept] = {}
    for item in found:
        concept_id = ids.get(item.normalized)
        if concept_id is not None and (concept_id not in best or item.confidence > best[concept_id].confidence):
            best[concept_id] = item
    return best


def source_columns(item: Item) -> dict[str, int | None]:
    """The source columns of a mention or source row of *item* (an issue or a wiki page)."""
    return {
        "source_issue_id": item[1] if item[0] == "issue" else None,
        "source_wiki_page_id": item[1] if item[0] == "wiki_page" else None,
    }


def source_match(model: Any, item: Item) -> Any:
    """The clause that picks *model* rows of *item*."""
    if item[0] == "issue":
        return model.source_issue_id == item[1]
    return model.source_wiki_page_id == item[1]


async def store_source(
    session: AsyncSession,
    project_id: int,
    item: Item,
    content_hash: str,
    found: list[ExtractedConcept] | None,
    provenance: Stamp,
) -> int:
    """Replace the mentions of source *item* with *found* (None: the answer was rejected); record *content_hash*.

    New mentions carry *provenance* (origin ``llm``). A mention a person
    confirmed or rejected is kept as it is, so a run never undoes that; so is
    a glossary rule's mention (the row of a concept both found is the rule's).
    Under the project's glossary lock, taken first: a merge cannot delete a concept a name resolved to.
    """
    await lock_project(session, project_id)
    await session.execute(
        delete(ConceptMention)
        .where(
            source_match(ConceptMention, item),
            ConceptMention.confirmed_at.is_(None),
            ConceptMention.rejected_at.is_(None),
            ConceptMention.origin != ORIGIN_RULE,
        )
        .execution_options(synchronize_session=False)
    )
    stored = 0
    if found:
        best = surest_per_concept(await concept_ids(session, project_id, found), found)
        rows = [
            {
                "concept_id": concept_id,
                **source_columns(item),
                "passage": c.passage,
                "span_start": c.span_start,
                "span_end": c.span_end,
                "confidence": c.confidence,
                **provenance.columns(),
            }
            for concept_id, c in best.items()
        ]
        if rows:
            await session.execute(pg_insert(ConceptMention).values(rows).on_conflict_do_nothing())
            stored = len(rows)
    status = SOURCE_STATUS_DONE if found is not None else SOURCE_STATUS_REJECTED
    insert = pg_insert(ConceptExtractionSource).values(
        project_id=project_id, **source_columns(item), content_hash=content_hash, status=status
    )
    await session.execute(
        insert.on_conflict_do_update(
            index_elements=["source_issue_id", "source_wiki_page_id"],
            set_={
                "project_id": project_id,
                "content_hash": content_hash,
                "status": status,
                "failures": 0,
                "extracted_at": func.now(),
            },
        )
    )
    return stored


async def drop_orphan_concepts(session: AsyncSession, project_id: int) -> None:
    """Drop the extracted concepts nothing mentions any more; a curated or archived concept always stays."""
    await lock_project(session, project_id)
    mentioned = exists(select(ConceptMention.id).where(ConceptMention.concept_id == EntityConcept.id))
    await session.execute(
        delete(EntityConcept)
        .where(
            EntityConcept.project_id == project_id,
            EntityConcept.curated_at.is_(None),
            EntityConcept.archived_at.is_(None),
            ~mentioned,
        )
        .execution_options(synchronize_session=False)
    )
