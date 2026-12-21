"""Glossary pages: a project's concepts with their aliases, and one concept with where it is mentioned.

- ``/projects/{key}/glossary/``: the concepts by name under their index
  letters, with search, a kind filter, "Show archived" and, while the
  project extracts concepts, "Show extracted". An htmx request that targets
  the results (``sp-glossary-results``) gets them alone, with the page URL
  pushed (``HX-Push-Url``).
- ``/projects/{key}/glossary/new/``: the form for a new concept (its aliases
  are added on the concept page, with a dry-run count each).
- ``/projects/{key}/glossary/{id}/``: the concept: kind, description,
  aliases (an editor with a dry-run count for ``manage_glossary``), its
  mentions grouped by issues and wiki pages, and Promote, "Merge into...",
  Archive or Restore as they apply. The writes are
  :mod:`specivo.web.pages.glossary_actions`.

Access is the REST API's (``glossary_access``): reading needs ``view_issues``
or ``view_wiki``, else the project's 404; a concept the reader may not see is
404; writing needs ``manage_glossary``, and without it the pages show no
write control. Signed-out visitors go to the login page. Every answer is
``private, no-store``. Names, aliases, descriptions and excerpts are plain
text: the templates print them escaped.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import HTMLResponse, Response

from specivo.core.app_url import prefixed
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError
from specivo.services import decision_access, glossary_access, glossary_match_count, glossary_pages
from specivo.services.glossary_service import GlossaryService
from specivo.web.deps import ProjectForReader, WebUser, get_templates
from specivo.web.pagination import LIST_PAGING, Paging

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.concept import EntityConcept
    from specivo.models.project import Project
    from specivo.models.user import User

router = APIRouter(tags=["web-glossary"], include_in_schema=False)
_glossary = GlossaryService()

HEADERS = {"Cache-Control": "private, no-store", "Vary": "HX-Request, HX-Target, HX-History-Restore-Request"}
#: The id of the list's results, which the filter form's htmx requests target.
RESULTS_ID = "sp-glossary-results"
#: A concept id fits int4; a larger number is a 422, not a database error.
ConceptId = Annotated[int, Path(ge=1, le=2_147_483_647)]


def list_path(key: str) -> str:
    return f"/projects/{key}/glossary/"


def concept_path(key: str, concept_id: int) -> str:
    return f"/projects/{key}/glossary/{concept_id}/"


def render(request: Request, template: str, context: dict[str, Any], status_code: int = 200) -> Response:
    response = get_templates().TemplateResponse(request, template, context=context, status_code=status_code)
    response.headers.update(HEADERS)
    return response


def nav(user: User, project: Project) -> dict[str, Any]:
    return {
        "user": user,
        "project": project,
        "active_project": project,
        "active_page": "glossary",
        "glossary_path": list_path(project.key),
        "kind_labels": glossary_pages.kind_labels(),
        "kinds": glossary_pages.KINDS,
    }


async def readable(db: AsyncSession, user: User, project: Project) -> Project:
    """*project* if *user* may read its glossary (``view_issues`` or ``view_wiki``); else the project's 404."""
    return await glossary_access.project_for_reader(db, user, project.key)


async def concept_for(db: AsyncSession, user: User, project: Project, concept_id: int) -> EntityConcept:
    """Concept *concept_id* of *project* if *user* may see it; else the concept's 404."""
    await readable(db, user, project)
    return await _glossary.get(db, user, project, concept_id)


async def concept_page_context(
    db: AsyncSession, user: User, project: Project, concept: EntityConcept, **extra: Any
) -> dict[str, Any]:
    return {
        **nav(user, project),
        **await glossary_pages.concept_context(db, user, project, concept),
        **extra,
    }


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------


def _wants_results(request: Request) -> bool:
    headers = request.headers
    return (
        headers.get("HX-Request") == "true"
        and headers.get("HX-Target") == RESULTS_ID
        and not headers.get("HX-History-Restore-Request")
    )


@router.get("/partials/projects/{project_key}/knowledge-navigation/", response_class=HTMLResponse)
async def knowledge_navigation(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Show the Glossary, Graph and Decisions links only to readers who may open those pages (the same read rule)."""
    if not await decision_access.can_read(db, user, project.id):
        return HTMLResponse("", headers=HEADERS)
    return render(request, "components/sidebar_knowledge.html", {"active_project": project, "active_page": ""})


@router.get("/projects/{project_key}/glossary/", response_class=HTMLResponse)
async def glossary_list(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    q: str = Query("", max_length=200),
    kind: str = Query("", max_length=40),
    extracted: str = Query("", max_length=5),
    archived: str = Query("", max_length=5),
    notice: str = Query("", max_length=20),
    paging: Paging = Depends(LIST_PAGING),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The project's glossary: concepts by name under their index letters (see the module docstring)."""
    await readable(db, user, project)
    query = glossary_pages.make_query(q, kind, extracted, archived)
    page = await glossary_pages.list_page(db, user, project, query, offset=paging.offset, limit=paging.limit)
    pairs = query.pairs(page.extraction_on)
    context = {
        **nav(user, project),
        "query": query,
        "page": page,
        "paging": paging,
        "query_string": urlencode(pairs),
        "base_url": list_path(project.key),
        "can_manage": await glossary_access.can_manage(db, user, project.id),
        "notice": notice,
    }
    if _wants_results(request):
        response = render(request, "pages/glossary/_results.html", context)
        url = list_path(project.key) + (f"?{urlencode(pairs)}" if pairs else "")
        response.headers["HX-Push-Url"] = prefixed(url)
        return response
    return render(request, "pages/glossary/list.html", context)


@router.get("/projects/{project_key}/glossary/new/", response_class=HTMLResponse)
async def glossary_new(request: Request, user: WebUser, project: ProjectForReader, db: AsyncSession = DB_SESSION):
    """The form for a new concept (``manage_glossary``)."""
    await readable(db, user, project)
    await glossary_access.require_manage(db, user, project)
    return render(request, "pages/glossary/new.html", {**nav(user, project), "form": {}, "errors": {}})


# ---------------------------------------------------------------------------
# The dry-run count of a term
# ---------------------------------------------------------------------------


@router.get("/projects/{project_key}/glossary/match-count/", response_class=HTMLResponse)
async def glossary_match_count_partial(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    term: str = Query("", max_length=250),
    name: str = Query("", max_length=200),
    match_case: str = Query("", max_length=5),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """How many issues and pages the reader may see *term* would match, as a sentence (``manage_glossary``)."""
    await readable(db, user, project)
    await glossary_access.require_manage(db, user, project)
    term = (term or name).strip()
    context: dict[str, Any] = {"term": term, "count": None, "error": None}
    if context["term"]:
        try:
            context["count"] = await glossary_match_count.count_matches(
                db, user, project, term, match_case=bool(match_case)
            )
        except AppError as exc:
            if exc.status_code != 422:
                raise
            context["error"] = glossary_pages.error_text(exc)
    return render(request, "pages/glossary/_match_count.html", context)


# ---------------------------------------------------------------------------
# One concept
# ---------------------------------------------------------------------------


@router.get("/projects/{project_key}/glossary/{concept_id}/", response_class=HTMLResponse)
async def glossary_concept(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    concept_id: ConceptId,
    notice: str = Query("", max_length=20),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """One concept: its names, description and mentions, and the actions the reader may take."""
    concept = await concept_for(db, user, project, concept_id)
    context = await concept_page_context(db, user, project, concept, errors={}, form={}, notice=notice)
    return render(request, "pages/glossary/concept.html", context)


@router.get("/projects/{project_key}/glossary/{concept_id}/mentions/", response_class=HTMLResponse)
async def glossary_mentions_partial(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    concept_id: ConceptId,
    source: str = Query("issue", pattern="^(issue|wiki_page|passage)$"),
    page: int = Query(2, ge=1, le=10_000),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The next rows of one group of mentions ("Show more"), with the next button when more remain."""
    concept = await concept_for(db, user, project, concept_id)
    can = await glossary_pages.abilities(db, user, project)
    group = await glossary_pages.mention_group(db, user, project, concept, source, can, page)
    context = {**nav(user, project), "concept": {"id": concept.id}, "group": group}
    return render(request, "pages/glossary/_mention_rows.html", context)
