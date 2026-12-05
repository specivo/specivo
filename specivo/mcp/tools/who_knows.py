"""MCP tool: who knows about an issue, a wiki page or a topic (``specivo.services.who_knows``)."""

from __future__ import annotations

import json

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.tools._common import _get_project, _log_tool
from specivo.mcp.untrusted import one_line_strings
from specivo.models.user import User
from specivo.services.security_audit_service import AuditEvent


async def _who_knows(
    session: AsyncSession,
    user: User,
    project_key: str,
    ref: str | None = None,
    query: str | None = None,
    limit: int = 5,
    include_assignee: bool = True,
) -> str:
    """JSON: the people ranked for *ref* or *query* in the project, names on one line."""
    from specivo.core.exceptions import NotFoundError
    from specivo.services.entity_link_nodes import HubReader
    from specivo.services.who_knows import who_knows

    project = await _get_project(session, user, project_key)
    hubs = HubReader(session, user)
    if not (await hubs.issues_readable(project.id) or await hubs.wiki_readable(project.id)):
        raise NotFoundError(f"Project '{project_key}' not found")
    answer = await who_knows(
        session, user, project, ref=ref, query=query, limit=limit, include_assignee=include_assignee
    )
    await _log_tool(
        session,
        user,
        AuditEvent.SEARCH_QUERY if query else AuditEvent.ISSUE_READ,
        "who_knows",
        {"project_key": project.key, "ref": ref, "query": query},
        project_id=project.id,
    )
    return json.dumps(one_line_strings(answer.as_dict()), ensure_ascii=False, indent=1)
