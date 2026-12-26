"""MCP tool: the context pack of an issue, a wiki page or a decision (``specivo.services.context_pack``)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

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
    await _mark_outside(session, data, compact_titles=format == "compact")
    if format == "compact":
        return compact(data, name=one_line, quote=content)
    return content_text(json.dumps(one_line_strings(data), ensure_ascii=False, indent=1), "context pack JSON")


async def _mark_outside(session: AsyncSession, data: dict[str, Any], *, compact_titles: bool) -> None:
    """Mark the subject and items that are mirrored issues, whose text an outside user wrote: one query.

    JSON entries get ``written_by_outside_user: true``; compact titles end with the mark.
    """
    from specivo.mcp.mirror_lines import OUTSIDE_KEY, OUTSIDE_MARK

    entries = [data["subject"], *(item for section in data.get("sections", []) for item in section["items"])]
    issues = [entry for entry in entries if entry.get("type") == "issue" and entry.get("ref")]
    outside = await _outside_refs(session, {entry["ref"] for entry in issues})
    for entry in issues:
        if entry["ref"] in outside:
            entry[OUTSIDE_KEY] = True
            if compact_titles:
                entry["title"] = f"{entry.get('title') or ''} {OUTSIDE_MARK}"


async def _outside_refs(session: AsyncSession, refs: set[str]) -> set[str]:
    """The refs (``ACME-12``) among *refs* of mirrored issues."""
    from sqlalchemy import select, tuple_

    from specivo.models.issue import Issue
    from specivo.models.issue_mirror import MirroredIssue

    keys: list[tuple[str, int]] = []
    for ref in refs:
        project_key, _, number = ref.rpartition("-")
        if project_key and number.isdigit():
            keys.append((project_key, int(number)))
    if not keys:
        return set()
    rows = await session.execute(
        select(Issue.project_key, Issue.sequence_number)
        .join(MirroredIssue, MirroredIssue.issue_id == Issue.id)
        .where(tuple_(Issue.project_key, Issue.sequence_number).in_(keys))
    )
    return {f"{key}-{number}" for key, number in rows.all()}
