"""MCP tool of the ``meetings`` toolset for a meeting series' speaker memory: list it, forget one label.

``op='list'`` also names the series' prepared meetings that its current rule
no longer has (``meeting_series_off_rule``), as the series page and the REST
``off_rule_meetings`` do.

Thin over ``meeting_series_memory``, as the REST routes
``/projects/{key}/meeting-series/{id}/speakers/`` are: the series is found as
there (``meeting_series_access.open_series``: the project within the key's
limit, the module and ``view_meetings``, a series the caller and an agent's
person may open, else "not found"); forgetting needs ``manage_meetings`` and
is audited by the service as a change of the series. Each call also writes a
``resource_access`` row (``_log_tool``).

Labels and names are text people wrote: one line each (``one_line``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from specivo.core.exceptions import ValidationError
from specivo.core.utils import utcnow
from specivo.mcp.tools._common import _log_tool
from specivo.mcp.tools.meeting_common import person, project_for_meetings
from specivo.mcp.untrusted import one_line
from specivo.services.entity_link_types import meeting_ref
from specivo.services.meeting_series_access import open_series
from specivo.services.meeting_series_memory import forget, speakers_out
from specivo.services.meeting_series_off_rule import off_rule_meetings
from specivo.services.meeting_service import principal_details
from specivo.services.permission_service import Permission
from specivo.services.security_audit_service import AuditEvent

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User
    from specivo.schemas.meeting_series import SeriesSpeakerOut

SERIES_SPEAKER_OPS: tuple[str, ...] = ("list", "forget")


def _speaker_line(item: SeriesSpeakerOut) -> str:
    """``- #5 "Alex Kim" -> Alex Kim (alex)`` or ``- #6 "Dana" -> Dana Wong (guest)``."""
    who = f"{one_line(item.person)} (guest)" if item.guest else person(item.user)
    return f'- #{item.id} "{one_line(item.label)}" -> {who}'


async def _series_speakers(
    session: AsyncSession, user: User, project_key: str, series_id: int, op: str, memory_id: int | None = None
) -> str:
    """List the series' remembered speaker labels, or forget one; see ``specivo_series_speakers``."""
    if op not in SERIES_SPEAKER_OPS:
        raise ValidationError(message=f"Invalid op '{op}'. Must be one of: {', '.join(SERIES_SPEAKER_OPS)}", field="op")
    if (op == "forget") != (memory_id is not None):
        raise ValidationError(
            message="memory_id (the #id from op='list') is needed with op='forget' and only there", field="memory_id"
        )
    permission = Permission.MANAGE_MEETINGS if op == "forget" else Permission.VIEW_MEETINGS
    project = await project_for_meetings(session, user, project_key)
    series = await open_series(session, project, series_id, user, permission)
    details: dict[str, Any] = {"series_id": series.id, "op": op, **principal_details(user)}
    if op == "forget" and memory_id is not None:
        await forget(session, series, memory_id, user)
        details["memory_id"] = memory_id
        await _log_tool(session, user, AuditEvent.RESOURCE_ACCESS, "series_speakers", details, project_id=project.id)
        return f"Forgot remembered speaker #{memory_id} of series {series.id}: the next import asks who it is."
    out = await speakers_out(session, series, user)
    off_rule = (await off_rule_meetings(session, [series], user, utcnow())).get(series.id, [])
    await _log_tool(session, user, AuditEvent.RESOURCE_ACCESS, "series_speakers", details, project_id=project.id)
    lines = (
        [f"Remembered speakers of series {series.id}: {len(out.items)}", *(_speaker_line(i) for i in out.items)]
        if out.items
        else [f"Remembered speakers of series {series.id}: none."]
    )
    if off_rule:
        refs = ", ".join(meeting_ref(project.key, m.number) for m in off_rule)
        lines.append(f"Prepared meetings off the series' current rule (move or delete them): {refs}")
    return "\n".join(lines)
