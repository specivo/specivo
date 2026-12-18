"""Glossary API: a project's curated concepts with their aliases, beside the concepts extraction finds.

All routes are under ``/projects/{key}/glossary/`` and address a concept by
its id. Reading needs ``view_issues`` or ``view_wiki`` in the project; a
project the caller cannot read answers 404 exactly like a missing one, for
every route, and so does a concept the caller may not see (an extracted one
found only in sources they may not open). Writes need ``manage_glossary``
(403 without it); an agent acting for a person also needs the person to hold
it (403 ``on_behalf_of_not_permitted``). See ``specivo.services.glossary_service``.

``GET /`` filters: ``q`` (text in the name or an alias), ``curated`` (true:
glossary concepts; false: extracted ones), ``kind`` and ``archived`` (true:
only archived concepts; default: only the others).

``GET /match-count/?term=`` is a dry run of a term (as an alias would be
matched, ``match_case`` as on an alias): how many issues and wiki pages the
caller may see it would match. Nothing is stored; it needs ``manage_glossary``
(see ``glossary_match_count`` for its cost limits).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from specivo.core.database import DB_SESSION
from specivo.core.security import get_current_user
from specivo.models.concept import EntityConcept
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.common import PaginatedResponse
from specivo.schemas.glossary import (
    ConceptKind,
    GlossaryConceptCreate,
    GlossaryConceptOut,
    GlossaryConceptUpdate,
    GlossaryMatchCountOut,
    GlossaryMentionOut,
    GlossaryMerge,
)
from specivo.services import glossary_access, glossary_match_count, glossary_merge
from specivo.services.glossary_service import GlossaryFilters, GlossaryService
from specivo.services.glossary_views import concepts_out, mentions_page

router = APIRouter(tags=["glossary"])
_glossary = GlossaryService()

_BASE = "/projects/{project_key}/glossary"
# A concept id fits int4; a larger number is a 422, not a database error.
ConceptId = Annotated[int, Path(ge=1, le=2_147_483_647)]


async def _found(db: AsyncSession, project_key: str, concept_id: int, user: User) -> tuple[Project, EntityConcept]:
    project = await glossary_access.project_for_reader(db, user, project_key)
    return project, await _glossary.get(db, user, project, concept_id)


async def _one(db: AsyncSession, user: User, project: Project, concept: EntityConcept) -> GlossaryConceptOut:
    return (await concepts_out(db, user, project, [concept]))[0]


@router.get(f"{_BASE}/", response_model=PaginatedResponse[GlossaryConceptOut])
async def list_glossary(
    project_key: str,
    q: str | None = Query(None, max_length=200, description="Text in the name or an alias"),
    curated: bool | None = Query(None, description="true: glossary concepts; false: extracted ones"),
    kind: ConceptKind | None = Query(None),
    archived: bool = Query(False, description="true: only archived concepts"),
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PaginatedResponse[GlossaryConceptOut]:
    """The project's concepts you may see, by name; see the module docstring for the filters."""
    project = await glossary_access.project_for_reader(db, current_user, project_key)
    filters = GlossaryFilters(q=q, curated=curated, kind=kind, archived=archived)
    rows, total = await _glossary.page(db, current_user, project, filters, offset=offset, limit=limit)
    items = await concepts_out(db, current_user, project, rows)
    return PaginatedResponse(total_count=total, offset=offset, limit=limit, items=items)


@router.post(f"{_BASE}/", response_model=GlossaryConceptOut, status_code=status.HTTP_201_CREATED)
async def create_glossary_concept(
    project_key: str,
    data: GlossaryConceptCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> GlossaryConceptOut:
    """Create a curated concept (``manage_glossary``); 422 ``glossary_term_taken`` names the concept holding a term."""
    project = await glossary_access.project_for_reader(db, current_user, project_key)
    concept = await _glossary.create(db, project, data, current_user)
    return await _one(db, current_user, project, concept)


@router.get(f"{_BASE}/match-count/", response_model=GlossaryMatchCountOut)
async def count_glossary_matches(
    project_key: str,
    term: str = Query(..., min_length=1, max_length=250, description="The term, as an alias would be written"),
    match_case: bool = Query(False, description="Match as written (for a short acronym such as CI)"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> GlossaryMatchCountOut:
    """How many issues and pages you may see *term* would match (``manage_glossary``).

    422 ``glossary_invalid_term`` for a bad term; ``capped`` when the scan stopped at its row limit.
    """
    project = await glossary_access.project_for_reader(db, current_user, project_key)
    await glossary_access.require_manage_read(db, current_user, project)
    counted = await glossary_match_count.count_matches(db, current_user, project, term, match_case=match_case)
    return GlossaryMatchCountOut(
        term=term,
        match_case=match_case,
        count=counted.total,
        issues=counted.issues,
        wiki_pages=counted.wiki_pages,
        capped=counted.capped,
    )


@router.get(f"{_BASE}/{{concept_id}}/", response_model=GlossaryConceptOut)
async def get_glossary_concept(
    project_key: str,
    concept_id: ConceptId,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> GlossaryConceptOut:
    """One concept, with its terms and the mentions you may see counted."""
    project, concept = await _found(db, project_key, concept_id, current_user)
    return await _one(db, current_user, project, concept)


@router.patch(f"{_BASE}/{{concept_id}}/", response_model=GlossaryConceptOut)
async def update_glossary_concept(
    project_key: str,
    concept_id: ConceptId,
    data: GlossaryConceptUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> GlossaryConceptOut:
    """Change a curated concept's name, kind, description or aliases (``manage_glossary``)."""
    project, concept = await _found(db, project_key, concept_id, current_user)
    concept = await _glossary.update(db, project, concept, data, current_user)
    return await _one(db, current_user, project, concept)


@router.delete(f"{_BASE}/{{concept_id}}/", status_code=status.HTTP_204_NO_CONTENT)
async def archive_glossary_concept(
    project_key: str,
    concept_id: ConceptId,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Archive a concept (``manage_glossary``): hidden, its terms kept; ``POST .../restore/`` brings it back."""
    project, concept = await _found(db, project_key, concept_id, current_user)
    await _glossary.archive(db, project, concept, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(f"{_BASE}/{{concept_id}}/restore/", response_model=GlossaryConceptOut)
async def restore_glossary_concept(
    project_key: str,
    concept_id: ConceptId,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> GlossaryConceptOut:
    """Bring an archived concept back (``manage_glossary``)."""
    project, concept = await _found(db, project_key, concept_id, current_user)
    concept = await _glossary.restore(db, project, concept, current_user)
    return await _one(db, current_user, project, concept)


@router.post(f"{_BASE}/{{concept_id}}/promote/", response_model=GlossaryConceptOut)
async def promote_glossary_concept(
    project_key: str,
    concept_id: ConceptId,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> GlossaryConceptOut:
    """Make an extracted concept curated (``manage_glossary``); a curated one is answered as it is."""
    project, concept = await _found(db, project_key, concept_id, current_user)
    concept = await _glossary.promote(db, project, concept, current_user)
    return await _one(db, current_user, project, concept)


@router.post(f"{_BASE}/{{concept_id}}/merge/", response_model=GlossaryConceptOut)
async def merge_glossary_concept(
    project_key: str,
    concept_id: ConceptId,
    data: GlossaryMerge,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> GlossaryConceptOut:
    """Merge this concept into the curated concept ``into``; answers the concept that remains."""
    project, concept = await _found(db, project_key, concept_id, current_user)
    await glossary_access.require_manage(db, current_user, project)
    into = await _glossary.get(db, current_user, project, data.into)
    into = await glossary_merge.merge(db, project, concept, into, current_user)
    return await _one(db, current_user, project, into)


@router.get(f"{_BASE}/{{concept_id}}/mentions/", response_model=PaginatedResponse[GlossaryMentionOut])
async def list_glossary_mentions(
    project_key: str,
    concept_id: ConceptId,
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PaginatedResponse[GlossaryMentionOut]:
    """Where the concept is mentioned, in the issues and pages you may see, best confidence first."""
    _project, concept = await _found(db, project_key, concept_id, current_user)
    items, total = await mentions_page(db, current_user, concept, offset=offset, limit=limit)
    return PaginatedResponse(total_count=total, offset=offset, limit=limit, items=items)
