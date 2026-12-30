"""Web search page: unified search across issues and wiki."""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import MAX_SEARCH_OFFSET
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AnonymousAccessDeniedError
from specivo.core.search_limits import enforce_search_rate_limit
from specivo.core.security import ANONYMOUS_SEARCH_MAX_LIMIT, ANONYMOUS_SEARCH_MAX_OFFSET
from specivo.core.sql_ids import id_in
from specivo.models.project import Project
from specivo.models.search_impression import CHANNEL_WEB
from specivo.schemas.search import SearchFilters, count_label
from specivo.services import search_impressions, search_projects, search_trace, search_unified
from specivo.services.audit_best_effort import best_effort_audit
from specivo.services.conversation_urls import chat_url_of_ref
from specivo.services.project_service import ProjectService
from specivo.services.search_keyword import SearchTimeoutError
from specivo.services.search_passages import KINDS_OF_SCOPE
from specivo.services.search_service import SearchService
from specivo.services.security_audit_service import SecurityAuditService
from specivo.web.deps import get_templates, get_web_reader, refuse_anonymous_web
from specivo.web.pagination import LIST_PAGING, Paging

# Metadata filter slug charset and value length cap (defense against crafted input).
_MF_SLUG_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_MV_MAX_LEN = 255

# Real-tag filter caps. Tag names are at most 64 chars (Tag.name column), and we
# cap the number of simultaneously-applied tags to keep the AND query bounded.
_TAG_VALUE_MAX = 64
_TAG_MAX = 20

if TYPE_CHECKING:
    from specivo.models.user import User

router = APIRouter(tags=["web-search"], include_in_schema=False)

_search_svc = SearchService()
_project_svc = ProjectService()
_audit_svc = SecurityAuditService()


@router.get("/search/", response_class=HTMLResponse)
async def search_page(  # noqa: PLR0913
    request: Request,
    response: Response,
    reader: object | None = Depends(get_web_reader, scope="function"),
    db: AsyncSession = DB_SESSION,
    q: str = Query(""),
    mode: str = Query("hybrid"),
    scope: str = Query("all"),
    project_key: str = Query(""),
    project_keys: list[str] = Query(default=[]),
    mf: str = Query("", description="Metadata field slug to filter by"),
    mv: str = Query("", description="Metadata value to filter by"),
    ma: int = Query(0, description="1 if the metadata field is array-typed"),
    tag: list[str] = Query(default=[], description="Tag name(s) to filter by (AND logic)"),
    paging: Paging = Depends(LIST_PAGING),
) -> Response:
    """Render the search page with results."""
    # Deep paging is clamped rather than refused, as for anonymous visitors
    # below: a hand-edited URL gets the last page search serves, not an error.
    paging = paging.bounded(max_offset=MAX_SEARCH_OFFSET)
    if reader is None:
        return refuse_anonymous_web(request)
    user = cast("User", reader)
    anonymous = user.is_anonymous

    # Every search is metered per client address, in every mode and for
    # everyone (specivo.core.search_limits); a page that only shows the empty
    # form costs nothing and is not counted. Over the limit this raises 429,
    # which renders as a page rather than the API's JSON error.
    if q.strip() or (mf.strip() and mv.strip()) or any(t.strip() for t in tag):
        await enforce_search_rate_limit(request, response, anonymous=anonymous)

    if anonymous:
        # The same bounds the JSON API enforces, reached by narrowing the
        # request instead of refusing it: a browser arrives with whatever the
        # form put in the URL. The mode is left as asked, hybrid by default.
        paging = paging.bounded(max_offset=ANONYMOUS_SEARCH_MAX_OFFSET, max_per_page=ANONYMOUS_SEARCH_MAX_LIMIT)
    keys = search_projects.split_keys(project_keys)
    try:
        projects = await search_projects.resolve(
            db, user, keys or ([project_key] if project_key else []), skip_missing=True
        )
    except AnonymousAccessDeniedError:
        return refuse_anonymous_web(request)
    # A legacy single-key link to a deleted project has always searched globally.
    project_ids = [project.id for project in projects] if keys or projects else None

    # An optional metadata containment filter from mf/mv/ma; invalid or
    # incomplete pairs are ignored (treated as "no filter").
    active_filters, mf_clean, mv_clean = _metadata_filter(mf, mv, ma)

    # The filter reads by the field's name, and a person or version it holds by theirs.
    mf_label, mv_label = await _metadata_filter_labels(db, user, project_ids, mf_clean, mv_clean)

    tag_clean = _clean_tag_names(tag)
    if tag_clean:
        if active_filters is None:
            active_filters = SearchFilters(tag_names=tag_clean)
        else:
            active_filters = active_filters.model_copy(update={"tag_names": tag_clean})

    scope = _scope_with(active_filters, scope, q)
    criteria = _SearchPageQuery(q, mode, scope, project_ids, paging, active_filters)
    found, trace = await _results(db, user, criteria)

    # Audit log the search/filter query. Never for an anonymous visitor: the
    # log exists to attribute a search to somebody, a crawler would add a row
    # per request under a single principal, and it is the only write on this
    # path — which the read-only transaction the request runs in would refuse
    # outright.
    search_id = ""
    if not anonymous and (q.strip() or active_filters is not None):
        search_id = await _log_search(
            db,
            request,
            user,
            _WebSearch(q, mode, scope, project_ids, paging.offset, active_filters, found, trace),
        )

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/search.html",
        context={
            "user": user,
            "anonymous": anonymous,
            "active_page": "search",
            "chat_url_of_ref": chat_url_of_ref,
            "query": q,
            "mode": mode,
            "scope": scope,
            "projects": projects,
            "mf": mf_clean,
            "mv": mv_clean,
            "mf_label": mf_label,
            "mv_label": mv_label,
            "ma": ma,
            "tags": [{"name": n} for n in tag_clean],
            "results": found.results,
            "total": found.total,
            **_count_labels(q, mode, found),
            "paging": paging,
            "type_counts": found.type_counts,
            # Set when meetings and chats were searched, and only for the last 12 months.
            "window": found.window,
            # Result links carry it with their rank, so the item view can record the open.
            "search_id": search_id,
        },
    )


@dataclass(frozen=True, slots=True)
class _WebSearch:
    """One search of the page: what was asked, and what it returned."""

    q: str
    mode: str
    scope: str
    project_ids: list[int] | None
    offset: int
    filters: SearchFilters | None
    found: search_unified.SearchPage
    trace: search_trace.SearchTrace


async def _log_search(db: AsyncSession, request: Request, user: User, search: _WebSearch) -> str:
    """The audit row of a signed-in user's search and, for a ranked one, its impression; the search id if stored.

    The page puts that id on its result links, so the item view can record the open.
    """

    async def audit(search_id: uuid.UUID) -> None:
        await _audit_search(db, request, user, search, search_id)

    def build(search_id: uuid.UUID) -> search_impressions.SearchRecord:
        return search_impressions.SearchRecord(
            search_id=search_id,
            channel=CHANNEL_WEB,
            mode="hybrid" if search.mode == "hybrid" else "keyword",
            scope=search.scope,
            results=search.found.results,
            total=search.found.total,
            offset=search.offset,
            project_id=search.project_ids[0] if search.project_ids and len(search.project_ids) == 1 else None,
            filters=search_impressions.filter_names(search.filters)
            + (["projects"] if search.project_ids and len(search.project_ids) > 1 else []),
            trace=search.trace,
        )

    search_id = await search_impressions.log_search(db, user, search.q, audit, build)
    return str(search_id) if search_id is not None else ""


def _count_labels(q: str, mode: str, found: search_unified.SearchPage) -> dict[str, Any]:
    """The total and per-type counts as shown: ``1000+`` once keyword search stopped counting.

    Only keyword search caps its counts: a query *q* in any *mode* but hybrid
    (see :func:`_keyword_or_hybrid`). When hybrid search's total is a
    lower bound (see ``SearchService.hybrid_page``), it and every per-type
    count read ``N+``: they count the same fused lists. Filter and tag
    listings count exactly.
    """
    capped = bool(q.strip()) and mode != "hybrid"

    def label(n: int) -> str:
        return f"{n}+" if found.total_is_lower_bound else count_label(n, capped=capped)

    return {
        "total_label": label(found.total),
        "count_labels": {name: label(n) for name, n in found.type_counts.items()},
    }


async def _metadata_filter_labels(
    db: AsyncSession, user: User, project_ids: list[int] | None, key: str, value: str
) -> tuple[str, str]:
    """The name of the metadata field *key* filters by, and of the person or version *value* names.

    From the issue metadata schemas of the projects searched (*project_ids*, or
    every project *user* may open). A value of a user or version field is
    named when *user* may see what it names; anything else reads as given.
    """
    if not key:
        return key, value
    from sqlalchemy import select

    from specivo.models.metadata_schema import MetadataSchema
    from specivo.services.activity_lookups import metadata_value_names
    from specivo.services.metadata_fields import field_labels, humanise

    stmt = (
        select(MetadataSchema)
        .join(Project, Project.id == MetadataSchema.project_id)
        .where(MetadataSchema.content_type == "issue")
    )
    if project_ids is not None:
        stmt = stmt.where(id_in(MetadataSchema.project_id, project_ids))
    readable = await _project_svc.accessible_projects_clause(db, user)
    if readable is not None:
        stmt = stmt.where(readable)
    schemas = list((await db.execute(stmt)).scalars().all())
    label = field_labels(schemas).get(key) or humanise(key)
    named = await metadata_value_names(db, user, schemas, {key: int(value) if value.isdigit() else value})
    return label, named.get(key, {}).get(value, value)


def _metadata_filter(mf: str, mv: str, ma: int) -> tuple[SearchFilters | None, str, str]:
    """The containment filter *mf* / *mv* / *ma* ask for, with the cleaned field and value.

    An invalid or incomplete pair gives no filter and blank field and value,
    so the template does not show a stale chip.
    """
    mf_clean = mf.strip()
    mv_clean = mv.strip()
    if mf_clean and mv_clean and _MF_SLUG_RE.match(mf_clean) and len(mv_clean) <= _MV_MAX_LEN:
        containment = {mf_clean: [mv_clean]} if ma else {mf_clean: mv_clean}
        return SearchFilters(metadata=containment), mf_clean, mv_clean
    return None, "", ""


def _scope_with(filters: SearchFilters | None, scope: str, q: str) -> str:
    """*scope*, or the one that fits *filters*: a tab that can hold no match is left."""
    if filters is None:
        return scope
    if filters.tag_names:
        # Tags only attach to issues and wiki pages ("all" is narrowed to them by the service).
        return scope if scope in ("issues", "wiki") else "all"
    if not q.strip():
        return "issues"  # only issues carry metadata
    return "all" if scope in KINDS_OF_SCOPE else scope


def _clean_tag_names(tag: list[str]) -> list[str]:
    """The real-tag filter from repeated ``tag=`` params (a comma-separated value is split too).

    Names are stripped, length-capped, deduplicated case-insensitively, and
    clamped to a sane maximum.
    """
    tag_clean: list[str] = []
    seen: set[str] = set()
    for raw in tag:
        for part in raw.split(",") if "," in raw else [raw]:
            name = part.strip()
            if not name or len(name) > _TAG_VALUE_MAX or name.lower() in seen:
                continue
            seen.add(name.lower())
            tag_clean.append(name)
            if len(tag_clean) >= _TAG_MAX:
                return tag_clean
    return tag_clean


async def _guarded(run: Awaitable[search_unified.SearchPage], message: str, *args: object) -> search_unified.SearchPage:
    """Await a search; a failure is logged with *message* and shows as no results."""
    try:
        return await run
    except SearchTimeoutError:
        # Expected under load or for a very broad query: no stack trace for it.
        logging.getLogger(__name__).warning("Search timed out")
    except Exception:
        logging.getLogger(__name__).exception(message, *args)
    search_trace.note_failure()
    return search_unified.SearchPage([], 0, {})


@dataclass(frozen=True, slots=True)
class _SearchPageQuery:
    query: str
    mode: str
    scope: str
    project_ids: list[int] | None
    paging: Paging
    filters: SearchFilters | None


async def _results(
    db: AsyncSession, user: User, criteria: _SearchPageQuery
) -> tuple[search_unified.SearchPage, search_trace.SearchTrace]:
    """The page of results, and the model a hybrid search ranked them with."""
    if criteria.query.strip():
        return await _keyword_or_hybrid(db, user, criteria)
    if criteria.filters is None:
        return search_unified.SearchPage([], 0, {}), search_trace.SearchTrace()
    message = "Tag filter search failed" if criteria.filters.tag_names else "Metadata filter search failed"
    return await _guarded(_listing(db, user, criteria), message), search_trace.SearchTrace()


async def _listing(db: AsyncSession, user: User, criteria: _SearchPageQuery) -> search_unified.SearchPage:
    """What the filters alone match, without a query."""
    kwargs: dict[str, Any] = {
        "user": user,
        "project_ids": criteria.project_ids,
        "offset": criteria.paging.offset,
        "limit": criteria.paging.limit,
        "filters": criteria.filters,
    }
    if criteria.filters is not None and criteria.filters.tag_names:
        return search_unified.SearchPage(*await _search_svc.filter_tagged(db, scope=criteria.scope, **kwargs))
    return search_unified.SearchPage(*await _search_svc.filter_issues(db, **kwargs))


async def _keyword_or_hybrid(
    db: AsyncSession, user: User, criteria: _SearchPageQuery
) -> tuple[search_unified.SearchPage, search_trace.SearchTrace]:
    wanted = search_unified.SearchRequest(
        query=criteria.query,
        mode="hybrid" if criteria.mode == "hybrid" else "keyword",
        scope=criteria.scope,
        project_ids=criteria.project_ids,
        offset=criteria.paging.offset,
        limit=criteria.paging.limit,
        filters=criteria.filters,
    )
    with search_trace.tracing() as trace:
        found = await _guarded(
            search_unified.search(db, user, wanted),
            "Search failed for q=%r scope=%s mode=%s",
            criteria.query,
            criteria.scope,
            criteria.mode,
        )
    return found, trace


async def _audit_search(
    db: AsyncSession, request: Request, user: User, search: _WebSearch, search_id: uuid.UUID
) -> None:
    """Record a signed-in user's search in the audit log (under *search_id*); a failure never breaks the page."""
    async with best_effort_audit(db, "search_query"):
        await _audit_svc.log_search_query(
            session=db,
            user_id=user.id,
            query=search.q,
            mode=search.mode,
            scope=search.scope,
            result_count=search.found.total,
            type_counts=search.found.type_counts or None,
            request=request,
            event_id=search_id,
        )
