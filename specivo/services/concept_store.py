"""Storing what extraction found: each found name resolved to a concept, new concepts added with their term.

A found name is resolved through ``concept_terms`` first, so a name that is a
curated concept's name or alias (the glossary) attaches to that concept. A
name no concept has becomes a new extracted concept with its primary term,
while the project is under ``CONCEPT_EXTRACTION_MAX_PER_PROJECT``.

Extraction stores a source under the project's glossary lock
(:func:`lock_project`), which the glossary service's writes (merge included)
take first, so a merge or a take-over never deletes a concept between the
moment a name is resolved and the moment its mention is inserted. Rule
matching (``glossary_matching``) does not take it.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from specivo.core.constants import CONCEPT_EXTRACTION_MAX_PER_PROJECT
from specivo.models.concept import ConceptTerm, EntityConcept

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.services.concept_extraction import ExtractedConcept

logger = logging.getLogger("specivo.services.concept_extraction")

#: The advisory lock class of a project's glossary (with the project id as the second key).
_GLOSSARY_LOCK = 672_001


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
