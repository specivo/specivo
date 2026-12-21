"""``specivo_agent_session(op="trail")``: the evidence trail of a write, as text.

Thin over ``specivo.services.evidence_trail`` (the same rules as the REST
route and the web panel). Refs and keys are one line each; a search's text,
which an agent typed, goes into a content block.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from specivo.core.exceptions import ValidationError
from specivo.mcp.tools._common import _log_tool
from specivo.mcp.untrusted import content, one_line
from specivo.services import evidence_trail
from specivo.services.evidence_trail_writes import ITEM_WIKI_PAGE
from specivo.services.security_audit_service import AuditEvent

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User
    from specivo.services.evidence_trail import Trail, TrailEntry

TOOL = "agent_session"


async def trail_text(session: AsyncSession, user: User, ref: str | None, version: int | None) -> str:
    """The trail of the write *ref* names (with *version* for a wiki page), for *user*."""
    if not ref or not ref.strip():
        raise ValidationError("op='trail' needs ref (ACME-12, ACME-12#3, wiki:ACME/slug, decision:ACME/4)", field="ref")
    write = await evidence_trail.open_trail(session, user, ref, version)
    trail = await evidence_trail.read(session, user, write)
    details: dict[str, object] = {"op": "trail", "ref": write.ref}
    if version is not None:
        details["version"] = version
    await _log_tool(session, user, AuditEvent.RESOURCE_ACCESS, TOOL, details, project_id=write.project_id)
    return format_trail(trail)


def format_trail(trail: Trail) -> str:
    """*trail* as lines, newest step first."""
    write = trail.write
    version = f" version {write.number}" if write.item[0] == ITEM_WIKI_PAGE else ""
    lines = [
        f"Evidence trail of {one_line(write.ref)}{version} (written {write.at.isoformat()}, agent session window "
        f"{write.agent_session_id}): what the session searched and read in Specivo before it, newest first."
    ]
    if trail.session_row_id is not None:
        lines.append(f"Agent session: {trail.session_row_id}")
    if not trail.entries:
        lines.append("No earlier steps of this session are recorded.")
    lines.extend(line for entry in trail.entries for line in _entry_lines(entry))
    if trail.hidden:
        lines.append("Some steps are not visible to you.")
    if trail.truncated:
        lines.append(f"Older steps are not shown (the trail holds {evidence_trail.TRAIL_LIMIT}).")
    lines.append(
        f"The trail lists Specivo steps only, at most {trail.retention_days} days back; a read shows what was "
        "available to the agent, not what it relied on."
    )
    return "\n".join(lines)


def _entry_lines(entry: TrailEntry) -> list[str]:
    head = f"- {entry.at.isoformat()} {entry.kind}: {one_line(entry.action)}"
    if entry.target:
        head += f" {one_line(entry.target)}"
    if entry.result_count is not None:
        head += f" ({entry.result_count} results)"
    if entry.opened:
        head += "; read after: " + ", ".join(one_line(ref) for ref in entry.opened)
    if entry.boundary:
        head += " [previous write to this item: the trail starts here]"
    return [head, *content(entry.query, "search text")]


__all__ = ["format_trail", "trail_text"]
