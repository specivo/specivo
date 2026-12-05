"""MCP tool: the context pack of an issue, a wiki page or a decision (``specivo.services.context_pack``)."""

from __future__ import annotations

import json
from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ValidationError
from specivo.core.time_window import parse_window
from specivo.mcp.tools._common import _log_tool
from specivo.mcp.untrusted import content, content_text, one_line, one_line_strings
from specivo.models.user import User
from specivo.services.security_audit_service import AuditEvent

CONTEXT_PACK_FORMATS = ("json", "compact")


async def _context_pack(
    session: AsyncSession,
    user: User,
    ref: str,
    budget_tokens: int,
    sections: Sequence[str] | None = None,
    as_of: str | None = None,
    format: str = "json",
) -> str:
    """The pack as marked text: JSON in one content block, or compact lines with each excerpt in its own block.

    Excerpts, titles and names are text people wrote, so neither form lets them
    reach the answer unmarked: the JSON (names and titles on one line) is one
    block of data, and the compact form puts names on one line and every
    excerpt in a block of its own.
    """
    from specivo.services.context_pack import build
    from specivo.services.context_pack_format import compact

    if format not in CONTEXT_PACK_FORMATS:
        raise ValidationError(f"format must be one of: {', '.join(CONTEXT_PACK_FORMATS)}", field="format")
    window = parse_window(as_of=as_of, tz=user.timezone)
    pack = await build(session, user, ref, budget_tokens=budget_tokens, sections=sections, window=window)
    # As the tools reading that item log it: the decision tools log a resource access.
    event = {"wiki_page": AuditEvent.WIKI_READ, "issue": AuditEvent.ISSUE_READ}.get(
        pack.subject.type, AuditEvent.RESOURCE_ACCESS
    )
    await _log_tool(
        session, user, event, "context_pack", {"ref": pack.subject.ref, "project_key": pack.subject.project}
    )
    data = pack.as_dict()
    if format == "compact":
        return compact(data, name=one_line, quote=content)
    return content_text(json.dumps(one_line_strings(data), ensure_ascii=False, indent=1), "context pack JSON")
