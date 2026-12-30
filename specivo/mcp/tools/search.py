"""MCP tool: keyword, semantic and hybrid search."""

from __future__ import annotations

import uuid
from datetime import UTC

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import replica_stickiness
from specivo.core.constants import MAX_QUERY_CHARS, MCP_SEARCH_MAX_LIMIT, SEARCH_SNIPPET_MAX_CHARS
from specivo.core.database import read_session, replica_configured, request_pin_keys
from specivo.core.exceptions import (
    AppError,
    ValidationError,
)
from specivo.core.search_limits import mcp_search_allowed
from specivo.mcp.client_context import agent_session_id_var
from specivo.mcp.mirror_lines import marked, outside_comment_ids, outside_issue_ids
from specivo.mcp.tools._common import _log_tool
from specivo.mcp.tools.links import _one_line_in_place
from specivo.mcp.untrusted import content_block, one_line
from specivo.models.search_impression import CHANNEL_MCP
from specivo.models.user import User
from specivo.schemas.search import SearchResult, SearchResultType, count_label
from specivo.services import search_impressions, search_projects, search_trace, search_unified
from specivo.services.audit_search_text import typed_query
from specivo.services.entity_link_compact import compact_edges
from specivo.services.entity_link_model import LinkGraph
from specivo.services.entity_link_query import expand_hits
from specivo.services.search_passages import KINDS_OF_SCOPE, PassageFilters
from specivo.services.security_audit_service import AuditEvent

SEARCH_MODES = ("hybrid", "keyword", "semantic")


_NO_FILTERS = PassageFilters()


async def _search(
    session: AsyncSession,
    user: User,
    query: str,
    project_key: str | None = None,
    scope: str = "all",
    limit: int = 10,
    mode: str = "hybrid",
    expand: int = 0,
    *,
    project_keys: list[str] | None = None,
    passages: PassageFilters = _NO_FILTERS,
) -> str:
    if mode not in SEARCH_MODES:
        raise ValidationError(f"Invalid mode '{mode}'. Must be one of: {', '.join(SEARCH_MODES)}")
    query = await admit_search(user, query)
    # The tool has no offset; its limit is the only depth a caller controls.
    limit = max(1, min(limit, MCP_SEARCH_MAX_LIMIT))

    pins = request_pin_keys() if replica_configured() else ()
    async with read_session(session, *pins) as reader:
        keys = project_keys if project_keys is not None else ([project_key] if project_key else [])
        projects = await search_projects.resolve(reader, user, keys)
        project_ids = [project.id for project in projects] if keys else None

        # Semantic and hybrid search that stopped before seeing every match report the matches they saw,
        # as a lower bound.
        with search_trace.tracing() as trace:
            wanted = search_unified.SearchRequest(query, mode, scope, project_ids, limit=limit, passages=passages)
            page = await search_unified.search(reader, user, wanted)
        results, total = page.results, page.total

        context = await expand_hits(reader, user, results) if expand else {}
        outside = await _outside(reader, results)
    found = _total_label(total, mode, page.total_is_lower_bound)
    # The hits are one block: titles and snippets are what people wrote, each on a line of its own.
    lines = [
        f"Search results for '{one_line(query)}' [mode={mode}] ({found} total):",
        *_window_lines(page, only_passages=bool(passages.names()) or scope in KINDS_OF_SCOPE),
        "",
        *(content_block(_hit_lines(results, context, outside), "search results") or ["  (no results)"]),
    ]

    async def audit(search_id: uuid.UUID) -> None:
        details = {**typed_query(query, user.id), "scope": scope, "mode": mode, "result_count": total, "expand": expand}
        await _log_tool(session, user, AuditEvent.SEARCH_QUERY, "search", details, event_id=search_id)

    def build(search_id: uuid.UUID) -> search_impressions.SearchRecord:
        return search_impressions.SearchRecord(
            search_id=search_id,
            channel=CHANNEL_MCP,
            mode=mode,
            scope=scope,
            results=results,
            total=total,
            project_id=project_ids[0] if project_ids and len(project_ids) == 1 else None,
            filters=(["projects"] if project_ids and len(project_ids) > 1 else []) + passages.names(),
            trace=trace,
            agent_session_id=agent_session_id_var.get(),
        )

    with replica_stickiness.ignore_bookkeeping(session):
        await search_impressions.log_search(session, user, query, audit, build)
    return "\n".join(lines)


async def _outside(session: AsyncSession, results: list[SearchResult]) -> set[tuple[str, int]]:
    """The hits an outside user wrote: mirrored issues and comments, as ``(type, id)``."""
    issues = await outside_issue_ids(session, [r.id for r in results if r.result_type == SearchResultType.ISSUE])
    found = [r.id for r in results if r.result_type == SearchResultType.COMMENT]
    comments = await outside_comment_ids(session, found)
    return {(SearchResultType.ISSUE, i) for i in issues} | {(SearchResultType.COMMENT, i) for i in comments}


def _window_lines(page: search_unified.SearchPage, *, only_passages: bool) -> list[str]:
    """Says that older passages were not searched, when the answer has passages or was asked for them."""
    has_passages = only_passages or any(r.result_type == SearchResultType.PASSAGE for r in page.results)
    if page.window is None or not has_passages:
        return []
    return ["Meetings and chats: the last 12 months; give date_from for older ones."]


def _passage_lines(r: SearchResult) -> list[str]:
    """``chat:ACME/7#p1532 [2026-12-03 10:41 Dana Wong] <title>``, times in UTC, then the text."""
    when = r.occurred_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M") if r.occurred_at is not None else ""
    who = " ".join(filter(None, (when, one_line(r.speaker) if r.speaker else "")))
    who += "; from a file" if r.imported else ""
    lines = [f"  {r.ref} [{who}] {one_line(r.title)}".rstrip()]
    if r.snippet:
        lines.append(f"    {one_line(r.snippet[:SEARCH_SNIPPET_MAX_CHARS])}")
    return lines


def _hit_lines(results: list[SearchResult], context: dict[int, LinkGraph], outside: set[tuple[str, int]]) -> list[str]:
    hits: list[str] = []
    for index, r in enumerate(results):
        if r.result_type == SearchResultType.PASSAGE:
            hits += _passage_lines(r)
            continue
        status = f" [{one_line(r.status)}]" if r.status else ""
        is_outside = (r.result_type, r.id) in outside
        hits.append(marked(f"  [{r.result_type}] {one_line(r.title)}  —  {one_line(r.subtitle)}{status}", is_outside))
        if r.snippet:
            hits.append(f"    {one_line(r.snippet[:SEARCH_SNIPPET_MAX_CHARS])}")
        if index in context:
            hits.extend(_context_lines(context[index]))
    return hits


async def admit_search(user: User, query: str) -> str:
    """429 when *user* has spent this minute's MCP searches; else the query, cut to ``MAX_QUERY_CHARS``.

    Every MCP tool that searches free text spends this per-user budget (``mcp_search``).
    """
    allowed, retry_after = await mcp_search_allowed(user.id)
    if not allowed:
        raise AppError(
            code="rate_limit_exceeded",
            message=f"Too many searches in the last minute. Try again in {retry_after} second(s).",
            status_code=429,
            details={"retry_after": retry_after},
        )
    return query[:MAX_QUERY_CHARS]


def _total_label(total: int, mode: str, lower_bound: bool) -> str:
    """The total as shown: ``1000+`` past keyword search's cap, ``N+`` when semantic or hybrid search stopped short."""
    return f"{total}+" if lower_bound else count_label(total, capped=mode == "keyword")


def _context_lines(graph: LinkGraph) -> list[str]:
    """The links of one hit, indented under it: its ref, then one line per edge."""
    _one_line_in_place(graph)
    root = one_line(graph.root.ref) if graph.root else "?"
    if not graph.edges:
        return [f"    links of {root}: none"]
    more = " (more left out)" if graph.truncated else ""
    return [f"    links of {root}{more}:", *(f"      {line}" for line in compact_edges(graph))]
