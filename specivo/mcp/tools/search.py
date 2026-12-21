"""MCP tool: keyword, semantic and hybrid search."""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import MAX_QUERY_CHARS, MCP_SEARCH_MAX_LIMIT, SEARCH_SNIPPET_MAX_CHARS
from specivo.core.exceptions import (
    AppError,
    NotFoundError,
    PermissionDeniedError,
    UnauthorizedError,
    ValidationError,
)
from specivo.core.search_limits import mcp_search_allowed
from specivo.mcp.client_context import agent_session_id_var
from specivo.mcp.tools._common import _log_tool, _project_svc, _search_svc
from specivo.mcp.tools.links import _one_line_in_place
from specivo.mcp.untrusted import content_block, one_line
from specivo.models.search_impression import CHANNEL_MCP
from specivo.models.user import User
from specivo.schemas.search import SearchResult, count_label
from specivo.services import search_impressions, search_trace
from specivo.services.entity_link_compact import compact_edges
from specivo.services.entity_link_model import LinkGraph
from specivo.services.entity_link_query import expand_hits
from specivo.services.security_audit_service import AuditEvent

SEARCH_MODES = ("hybrid", "keyword", "semantic")


async def _search(
    session: AsyncSession,
    user: User,
    query: str,
    project_key: str | None = None,
    scope: str = "all",
    limit: int = 10,
    mode: str = "hybrid",
    expand: int = 0,
) -> str:
    if mode not in SEARCH_MODES:
        raise ValidationError(f"Invalid mode '{mode}'. Must be one of: {', '.join(SEARCH_MODES)}")
    query = await admit_search(user, query)
    # The tool has no offset; its limit is the only depth a caller controls.
    limit = max(1, min(limit, MCP_SEARCH_MAX_LIMIT))

    project_id: int | None = None
    if project_key:
        # A private project the caller is not a member of, or one outside the
        # API key's limit, is "not found" exactly like a missing key.
        try:
            project = await _project_svc.get_readable_by_key(session, project_key, user)
        except PermissionDeniedError, UnauthorizedError:
            # Any other refusal reads as a missing key too, word for word.
            raise NotFoundError(f"Project '{project_key}' not found") from None
        project_id = project.id

    # Semantic and hybrid search that stopped before seeing every match report the matches they saw,
    # as a lower bound.
    with search_trace.tracing() as trace:
        results, total, lower_bound = await _run(session, user, query, mode, project_id, scope, limit)

    context = await expand_hits(session, user, results) if expand else {}
    hits: list[str] = []
    for index, r in enumerate(results):
        status = f" [{one_line(r.status)}]" if r.status else ""
        hits.append(f"  [{r.result_type}] {one_line(r.title)}  —  {one_line(r.subtitle)}{status}")
        if r.snippet:
            hits.append(f"    {one_line(r.snippet[:SEARCH_SNIPPET_MAX_CHARS])}")
        if index in context:
            hits.extend(_context_lines(context[index]))
    # The hits are one block: titles and snippets are what people wrote, each on a line of its own.
    lines = [
        f"Search results for '{one_line(query)}' [mode={mode}] ({_total_label(total, mode, lower_bound)} total):",
        "",
        *(content_block(hits, "search results") or ["  (no results)"]),
    ]

    async def audit(search_id: uuid.UUID) -> None:
        details = {"query": query, "scope": scope, "mode": mode, "result_count": total, "expand": expand}
        await _log_tool(session, user, AuditEvent.SEARCH_QUERY, "search", details, event_id=search_id)

    def build(search_id: uuid.UUID) -> search_impressions.SearchRecord:
        return search_impressions.SearchRecord(
            search_id=search_id,
            channel=CHANNEL_MCP,
            mode=mode,
            scope=scope,
            results=results,
            total=total,
            project_id=project_id,
            trace=trace,
            agent_session_id=agent_session_id_var.get(),
        )

    await search_impressions.log_search(session, user, query, audit, build)
    return "\n".join(lines)


async def _run(
    session: AsyncSession, user: User, query: str, mode: str, project_id: int | None, scope: str, limit: int
) -> tuple[list[SearchResult], int, bool]:
    """The first page of *query* in *mode*: ``(results, total, whether the total is a lower bound)``."""
    if mode == "hybrid":
        results, total, _type_counts, lower_bound = await _search_svc.hybrid_page(
            session, query, user=user, project_id=project_id, scope=scope, limit=limit
        )
        return results, total, lower_bound
    if mode == "semantic":
        results, total, lower_bound = await _search_svc.semantic_search(
            session, query, user=user, project_id=project_id, limit=limit, scope=scope
        )
        return results, total, lower_bound
    results, total, _type_counts = await _search_svc.search(
        session, query, user=user, project_id=project_id, scope=scope, limit=limit
    )
    return results, total, False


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
