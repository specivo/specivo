"""Search API — full-text search across issues and wiki pages (M2.3, M7.2, M7.3)."""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import MAX_SEARCH_OFFSET, SEARCH_COUNT_CAP
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import (
    AnonymousAccessDeniedError,
    ValidationError,
)
from specivo.core.search_limits import enforce_search_rate_limit
from specivo.core.security import (
    ANONYMOUS_SEARCH_MAX_LIMIT,
    ANONYMOUS_SEARCH_MAX_OFFSET,
    get_reader,
)
from specivo.models.search_impression import CHANNEL_API
from specivo.models.user import User
from specivo.schemas.links import LinkGraphOut
from specivo.schemas.search import SearchFilters, SearchResponse, SearchResult, count_is_lower_bound
from specivo.services import search_impressions, search_projects, search_trace, search_unified
from specivo.services.audit_best_effort import best_effort_audit
from specivo.services.entity_link_query import expand_hits
from specivo.services.search_passages import KINDS_OF_SCOPE, PassageFilters, parse_filters
from specivo.services.search_service import SearchService
from specivo.services.security_audit_service import SecurityAuditService

logger = logging.getLogger(__name__)

router = APIRouter(tags=["search"])
_service = SearchService()
_audit_service = SecurityAuditService()

# Bounds for the raw ``metadata`` containment filter, to keep crafted payloads small.
_METADATA_FILTER_MAX_BYTES = 2048
_METADATA_FILTER_MAX_KEYS = 10

# Real-tag filter caps (mirror the web search page).
_TAG_VALUE_MAX = 64
_TAG_MAX = 20

# How far a visitor without an account may page. Defined in
# specivo.core.security, which the web search page reads too, so the API's
# bounds and the page's cannot drift apart.
_ANONYMOUS_SEARCH_MAX_LIMIT = ANONYMOUS_SEARCH_MAX_LIMIT
_ANONYMOUS_SEARCH_MAX_OFFSET = ANONYMOUS_SEARCH_MAX_OFFSET


async def _search_budget(
    request: Request,
    response: Response,
    user: User = Depends(get_reader, scope="function"),
) -> None:
    """Spend one search from the caller's per-IP budget (specivo.core.search_limits).

    A dependency of its own rather than a ``rate_limit`` on the route, because
    which bucket applies is only known once ``get_reader`` has resolved the
    caller: a visitor without an account spends ``anon_search``, anyone signed
    in spends ``search``. ``get_reader`` is the same callable the route
    depends on, so FastAPI resolves it once and both see one principal.
    """
    await enforce_search_rate_limit(request, response, anonymous=user.is_anonymous)


def _clean_tag_names(tag: list[str]) -> list[str]:
    """Normalize repeated ``tag`` params: strip, length-cap, dedupe, clamp count."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in tag:
        for part in raw.split(",") if "," in raw else [raw]:
            name = part.strip()
            if not name or len(name) > _TAG_VALUE_MAX:
                continue
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(name)
            if len(out) >= _TAG_MAX:
                return out
    return out


async def _resolve_project_filter(
    db: AsyncSession, user: User, project_key: str | None, project_keys: list[str] | None
) -> tuple[int | None, list[int] | None]:
    """Preserve the single-key and missing-key behavior of the REST search filter."""
    if project_keys is None:
        if project_key is None:
            return None, None
        projects = await search_projects.resolve(db, user, [project_key], skip_missing=True)
        if not projects:
            raise ValidationError(message=f"Project with key '{project_key}' not found", field="project_key")
        return projects[0].id, None

    keys = search_projects.split_keys(project_keys, limit=search_projects.MAX_SEARCH_PROJECTS + 1)
    if len(keys) > search_projects.MAX_SEARCH_PROJECTS:
        raise ValidationError(
            message=f"Use at most {search_projects.MAX_SEARCH_PROJECTS} project keys", field="project_keys"
        )
    if not keys:
        return None, None
    projects = await search_projects.resolve(db, user, keys, skip_missing=True)
    if not projects:
        raise ValidationError(message="None of the specified project keys were found", field="project_keys")
    return None, [project.id for project in projects]


def _parse_metadata_filter(metadata: str | None) -> dict | None:
    """The ``metadata`` containment filter as a dict, ``None`` when blank; size, JSON and key count are checked."""
    if metadata is None or not metadata.strip():
        return None
    # Cap the raw payload size before parsing to bound resource use.
    if len(metadata) > _METADATA_FILTER_MAX_BYTES:
        raise ValidationError(message="Metadata filter is too large", field="metadata")
    try:
        loaded = json.loads(metadata)
    except json.JSONDecodeError:
        raise ValidationError(  # noqa: B904
            message="Invalid JSON in metadata filter",
            field="metadata",
        )
    if not isinstance(loaded, dict):
        raise ValidationError(
            message="Metadata filter must be a JSON object",
            field="metadata",
        )
    if len(loaded) > _METADATA_FILTER_MAX_KEYS:
        raise ValidationError(
            message="Metadata filter has too many keys",
            field="metadata",
        )
    return loaded


@dataclass(frozen=True, slots=True)
class _SearchRequest:
    """The resolved arguments of one search."""

    query: str
    mode: str
    scope: str
    project_id: int | None
    project_ids: list[int] | None
    offset: int
    limit: int
    filters: SearchFilters | None
    #: What narrows it to some passages of meetings and chats.
    passages: PassageFilters
    #: Whether a tag filter is given (a tag-only listing when there is no query).
    tagged: bool


async def _run_search(db: AsyncSession, user: User, req: _SearchRequest) -> search_unified.SearchPage:
    """Run *req* in the service method its query and mode call for.

    Without a query it is a filter listing (tagged items, else issues);
    with one, the mode picks keyword, semantic or hybrid search. Semantic
    search reports no counts per type. Semantic and hybrid search report a
    lower-bound total when they stopped before they saw every match.
    """
    search_unified.check_filters(req.scope, req.passages, req.filters)
    if req.query.strip():
        project_ids = [req.project_id] if req.project_id is not None else req.project_ids
        wanted = search_unified.SearchRequest(
            req.query, req.mode, req.scope, project_ids, req.offset, req.limit, req.filters, req.passages
        )
        return await search_unified.search(db, user, wanted)
    common: dict[str, Any] = {
        "session": db,
        "user": user,
        "project_id": req.project_id,
        "project_ids": req.project_ids,
        "offset": req.offset,
        "limit": req.limit,
        "filters": req.filters,
    }
    if req.tagged:
        # Tag-only listing — issues + wiki, ordered by recency.
        return search_unified.SearchPage(*await _service.filter_tagged(**common, scope=req.scope))
    # Metadata/attribute-only listing — no full-text term.
    return search_unified.SearchPage(*await _service.filter_issues(**common))


async def _audit_search(
    db: AsyncSession,
    request: Request,
    user: User,
    *,
    query: str,
    mode: str,
    scope: str,
    filters: SearchFilters | None,
    result_count: int,
    type_counts: dict[str, int],
    search_id: uuid.UUID,
) -> None:
    """Record a signed-in caller's search in the audit log; a failure is logged and never fails the search."""
    async with best_effort_audit(db, "search_query"):
        filter_details: dict | None = None
        if filters is not None:
            filter_details = _filter_details(filters)
        await _audit_service.log_search_query(
            session=db,
            user_id=user.id,
            query=query,
            mode=mode,
            scope=scope,
            filters=filter_details,
            result_count=result_count,
            type_counts=type_counts if mode != "semantic" else None,
            request=request,
            event_id=search_id,
        )


def _filter_details(filters: SearchFilters) -> dict[str, Any]:
    """The filters in use, as the audit row records them (dates as ISO strings)."""
    details = {k: v for k, v in filters.model_dump().items() if v is not None}
    return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in details.items()}


@dataclass(frozen=True, slots=True)
class _Ran:
    """What a search returned, and the model it ranked with."""

    items: list[SearchResult]
    total: int
    type_counts: dict[str, int]
    trace: search_trace.SearchTrace


async def _log_search(db: AsyncSession, request: Request, user: User, req: _SearchRequest, ran: _Ran) -> None:
    """The audit row of a signed-in caller's search and, for a ranked search, its impression under the same id."""

    async def audit(search_id: uuid.UUID) -> None:
        await _audit_search(
            db,
            request,
            user,
            query=req.query,
            mode=req.mode,
            scope=req.scope,
            filters=req.filters,
            result_count=ran.total,
            type_counts=ran.type_counts,
            search_id=search_id,
        )

    def build(search_id: uuid.UUID) -> search_impressions.SearchRecord:
        return search_impressions.SearchRecord(
            search_id=search_id,
            channel=CHANNEL_API,
            mode=req.mode,
            scope=req.scope,
            results=ran.items,
            total=ran.total,
            offset=req.offset,
            project_id=_single_project(req),
            filters=search_impressions.filter_names(req.filters)
            + req.passages.names()
            + (["projects"] if len(req.project_ids or ()) > 1 else []),
            trace=ran.trace,
        )

    await search_impressions.log_search(db, user, req.query, audit, build)


def _single_project(req: _SearchRequest) -> int | None:
    """The one project the search was limited to, if any; several projects are recorded as a filter."""
    if req.project_id is not None:
        return req.project_id
    return req.project_ids[0] if req.project_ids and len(req.project_ids) == 1 else None


def _reported_total(query: str, mode: str, total: int, lower_bound: bool) -> tuple[int, bool]:
    """The total a search response reports, and whether more match than it says.

    Keyword search stops counting past ``SEARCH_COUNT_CAP`` and reports the
    cap; semantic and hybrid search report the matches they saw when they
    stopped before seeing every match (*lower_bound*); the other listings
    count exactly.
    """
    if mode == "keyword" and bool(query.strip()) and count_is_lower_bound(total):
        return SEARCH_COUNT_CAP, True
    return total, lower_bound


@router.get(
    "/search/",
    response_model=SearchResponse,
    responses={429: {"description": "rate_limit_exceeded: the per-IP search budget is spent; see Retry-After"}},
)
async def search(  # noqa: PLR0913
    request: Request,
    q: str = Query("", description="Search query (optional when a metadata filter is given)"),
    project_key: str | None = Query(None, description="Scope to a specific project"),
    project_keys: list[str] | None = Query(
        None,
        description=(
            f"Up to {search_projects.MAX_SEARCH_PROJECTS} project keys (repeated or comma-separated). "
            "Overrides project_key."
        ),
    ),
    scope: str = Query(
        "all",
        pattern="^(all|issues|wiki|comments|attachments|decisions|conversations|meetings|chats)$",
        description="Search scope; `conversations` is meetings and chats",
    ),
    mode: str = Query("keyword", pattern="^(keyword|semantic|hybrid)$", description="Search mode"),
    offset: int = Query(0, ge=0, le=MAX_SEARCH_OFFSET, description="Pagination offset"),
    limit: int = Query(25, ge=1, le=100, description="Pagination limit"),
    # Metadata filters
    tracker_id: int | None = Query(None, description="Filter by tracker ID"),
    status_id: int | None = Query(None, description="Filter by status ID"),
    priority_id: int | None = Query(None, description="Filter by priority ID"),
    assigned_to_id: int | None = Query(None, description="Filter by assigned user ID"),
    author_id: int | None = Query(None, description="Filter by author user ID"),
    category_id: int | None = Query(None, description="Filter by category ID"),
    fixed_version_id: int | None = Query(None, description="Filter by version ID"),
    created_after: datetime | None = Query(None, description="Issues created after"),
    created_before: datetime | None = Query(None, description="Issues created before"),
    updated_after: datetime | None = Query(None, description="Issues updated after"),
    updated_before: datetime | None = Query(None, description="Issues updated before"),
    metadata: str | None = Query(None, description="JSONB containment filter (JSON string)"),
    tag: list[str] = Query(default=[], description="Real-tag name(s) to filter by (AND logic)"),
    # Filters of meetings and chats: any of them leaves only passages in the results
    kind: Literal["meeting", "chat"] | None = Query(None, description="Only passages of meetings, or of chats"),
    speaker: str | None = Query(
        None, max_length=200, description="Who said it: a login, a name in the conversation, or `me`"
    ),
    client: str | None = Query(None, max_length=100, description="Only this client's chats and meetings, by its key"),
    conversation: str | None = Query(
        None, max_length=200, description="Only this conversation: `chat:ACME/7` or `meeting:ACME/12`"
    ),
    thread: int | None = Query(None, gt=0, le=2**63 - 1, description="Only this thread of a chat (its id)"),
    date_from: str | None = Query(
        None,
        max_length=64,
        description=(
            "Said or written from this ISO date or date-time on, in your time zone. Without date_from and date_to, "
            "meetings and chats are searched for the last 12 months (`window` in the answer)"
        ),
    ),
    date_to: str | None = Query(
        None, max_length=64, description="Said or written up to this ISO date (all of that day) or date-time"
    ),
    expand: int = Query(
        0,
        ge=0,
        le=1,
        description=(
            "1 to add `links` to the top 5 issue and wiki page hits: their neighbours in the link graph, "
            "one hop, at most 10 each, only what you may see"
        ),
    ),
    user: User = Depends(get_reader, scope="function"),
    _budget: None = Depends(_search_budget),
    db: AsyncSession = DB_SESSION,
) -> SearchResponse:
    """Search across issues, wiki pages, comments, attachments, decisions, meetings and chats.

    Supports three modes:
    - keyword: Full-text search using PostgreSQL tsvector (default)
    - semantic: Vector similarity search using pgvector embeddings
    - hybrid: RRF fusion of keyword + semantic results

    Results are sorted by relevance score (descending).
    With ``expand=1`` the top 5 issue and wiki page hits also carry ``links``:
    what each is linked to and from in the link graph, one hop (the shape of
    ``GET /issues/{ref}/links/``, at most 10 neighbours, tags, versions and
    other structured nodes as leaves), filtered for the caller.
    Access control enforces per-project visibility rules; what was said in a
    meeting or a chat is found only by those who may open it.

    Every caller is metered per client address, in every mode (429 with
    ``Retry-After`` over the limit). A visitor without an account may use
    every mode too, over a short page, and only ever sees what the anonymous
    visibility rules admit; a project filter that names a project they may not
    read is refused the same way one naming no project at all is.
    """
    anonymous = user.is_anonymous
    if anonymous and (limit > _ANONYMOUS_SEARCH_MAX_LIMIT or offset > _ANONYMOUS_SEARCH_MAX_OFFSET):
        raise AnonymousAccessDeniedError()

    project_id, project_ids = await _resolve_project_filter(db, user, project_key, project_keys)
    parsed_metadata = _parse_metadata_filter(metadata)
    tag_names = _clean_tag_names(tag)

    filters = SearchFilters(
        tracker_id=tracker_id,
        status_id=status_id,
        priority_id=priority_id,
        assigned_to_id=assigned_to_id,
        author_id=author_id,
        category_id=category_id,
        fixed_version_id=fixed_version_id,
        created_after=created_after,
        created_before=created_before,
        updated_after=updated_after,
        updated_before=updated_before,
        metadata=parsed_metadata,
        tag_names=tag_names or None,
    )

    # Check if any filters are active
    has_filters = any(
        v is not None
        for v in (
            tracker_id,
            status_id,
            priority_id,
            assigned_to_id,
            author_id,
            category_id,
            fixed_version_id,
            created_after,
            created_before,
            updated_after,
            updated_before,
            parsed_metadata,
        )
    ) or bool(tag_names)

    # Tags attach only to issues and wiki pages; coerce non-taggable scopes.
    if tag_names and scope not in ("issues", "wiki", *KINDS_OF_SCOPE):
        scope = "all"

    if not q.strip() and not has_filters:
        raise ValidationError(
            message="Provide a search query or a filter",
            field="q",
        )

    search_request = _SearchRequest(
        query=q,
        mode=mode,
        scope=scope,
        project_id=project_id,
        project_ids=project_ids,
        offset=offset,
        limit=limit,
        filters=filters if has_filters else None,
        tagged=bool(tag_names),
        passages=parse_filters(
            kind=kind,
            speaker=speaker,
            client=client,
            conversation=conversation,
            thread=thread,
            date_from=date_from,
            date_to=date_to,
            time_zone=user.timezone,
        ),
    )
    with search_trace.tracing() as trace:
        page = await _run_search(db, user, search_request)
    items, total_count, type_counts = page.results, page.total, page.type_counts

    # Audit log the search query. Skipped for anonymous visitors, and this is
    # the guard that matters most: unlike ``log_event``, ``log_search_query``
    # writes unconditionally, so
    # without this an anonymous crawl would persist one row per request. It is
    # also the only write on this path, which a read-only transaction would
    # otherwise refuse outright.
    if not anonymous:
        await _log_search(db, request, user, search_request, _Ran(items, total_count, type_counts, trace))

    if expand:
        for index, graph in (await expand_hits(db, user, items)).items():
            items[index].links = LinkGraphOut.model_validate(graph.as_dict())

    total_count, lower_bound = _reported_total(q, mode, total_count, page.total_is_lower_bound)
    return SearchResponse(
        total_count=total_count,
        total_is_lower_bound=lower_bound,
        offset=offset,
        limit=limit,
        items=items,
        window=page.window,
    )
