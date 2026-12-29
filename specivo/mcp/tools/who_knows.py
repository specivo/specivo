"""MCP tool: who knows about an issue, a wiki page or a topic (``specivo.services.who_knows``)."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.tools._common import _get_project, _log_tool
from specivo.mcp.untrusted import one_line_strings
from specivo.models.user import User
from specivo.services.security_audit_service import AuditEvent


def _audit_event(ref: str | None, query: str | None) -> AuditEvent:
    if query:
        return AuditEvent.SEARCH_QUERY
    return AuditEvent.WIKI_READ if (ref or "").strip().startswith("wiki:") else AuditEvent.ISSUE_READ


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
    from specivo.mcp.tools.search import admit_search
    from specivo.services import acting_principal
    from specivo.services.audit_search_text import ON_BEHALF_OF, QUERY
    from specivo.services.who_knows import who_knows

    if query:
        query = await admit_search(user, query)
    project = await _get_project(session, user, project_key)
    answer = await who_knows(
        session, user, project, ref=ref, query=query, limit=limit, include_assignee=include_assignee
    )
    details: dict[str, Any] = {"project_key": project.key, "ref": ref, QUERY: query}
    person = acting_principal.person_acted_for(user.id)
    if query and person is not None:
        details[ON_BEHALF_OF] = person  # who may read the query in the agent's steps
    await _log_tool(session, user, _audit_event(ref, query), "who_knows", details, project_id=project.id)
    return json.dumps(one_line_strings(answer.as_dict()), ensure_ascii=False, indent=1)
