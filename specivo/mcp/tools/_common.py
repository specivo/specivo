"""Shared helpers for the MCP tool implementations: service instances, audit logging, project access.

The ``_*`` tool functions in this package accept an explicit ``session`` and
``user``, delegate to the service layer, and return a formatted string. The
MCP ``@mcp.tool()`` wrappers in ``specivo.mcp.register`` resolve auth and
session, then call them.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.i18n import recipient_timezone
from specivo.mcp.client_context import agent_session_id_var
from specivo.mcp.untrusted import content, one_line
from specivo.models.agent_session import AgentSession
from specivo.models.project import Project
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import agent_read_guard
from specivo.services.entity_link_refs import RefError
from specivo.services.entity_link_service import EntityLinkService
from specivo.services.entity_link_types import MEETING, meeting_ref, parse_item_ref
from specivo.services.issue_service import IssueService
from specivo.services.journal_service import JournalService
from specivo.services.permission_service import Permission, check_permission
from specivo.services.project_service import ProjectService
from specivo.services.recurring_pattern_service import RecurringPatternService
from specivo.services.relation_service import RelationService
from specivo.services.search_service import SearchService
from specivo.services.security_audit_service import AuditEvent, bounded_log, current_request_info
from specivo.services.sprint_service import SprintService
from specivo.services.tag_service import TagService
from specivo.services.time_entry_service import TimeEntryService
from specivo.services.version_service import VersionService
from specivo.services.wiki_service import WikiService

_issue_svc = IssueService()
_link_svc = EntityLinkService()
_project_svc = ProjectService()
_wiki_svc = WikiService()
_search_svc = SearchService()
_journal_svc = JournalService()
_time_entry_svc = TimeEntryService()
_version_svc = VersionService()
_relation_svc = RelationService()
_sprint_svc = SprintService()
_recurring_pattern_svc = RecurringPatternService()
_tag_svc = TagService()


async def _log_tool(
    session: AsyncSession,
    user: User,
    event_type: str | AuditEvent,
    tool_name: str,
    details: dict | None = None,
    project_id: int | None = None,
    *,
    event_id: uuid.UUID | None = None,
) -> None:
    """Log an MCP tool call, with where the call came from when the request's audit context reaches it.

    *event_id* names the row when the caller needs to point at it (a search's impression does).

    A call that names a project (``project_key`` in *details*) without *project_id* gets that
    project's id, so the row shows on the project's agent session timeline.

    The row names the agent session of the call (``agent_session_id_var``),
    and that session's ``tool_call_count`` goes up by one in the same
    transaction, so a tool call that rolls back is neither logged nor counted
    (a refusal that should show anyway rolls back first and then logs, as ``specivo_reschedule`` does).
    """
    log_details = {"tool": tool_name, "source": "mcp", **(details or {})}
    if project_id is None and isinstance(log_details.get("project_key"), str):
        # A call in a project names it on the row, so the project's agent session timeline shows it.
        project_id = await session.scalar(
            select(Project.id).where(func.upper(Project.key) == log_details["project_key"].strip().upper())
        )
    row = _tool_row(user, event_type, log_details, project_id)
    if event_id is not None:
        row.event_id = event_id
    session.add(row)
    agent_session_id = agent_session_id_var.get()
    if agent_session_id is not None:
        await session.execute(
            update(AgentSession)
            .where(AgentSession.id == agent_session_id)
            .values(tool_call_count=AgentSession.tool_call_count + 1)
            .execution_options(synchronize_session=False)
        )
    await session.flush()


def _tool_row(user: User, event_type: str | AuditEvent, details: dict, project_id: int | None) -> SecurityAuditLog:
    return bounded_log(
        {
            "event_type": str(event_type),
            "user_id": user.id,
            "project_id": project_id,
            "agent_session_id": agent_session_id_var.get(),
            "details": details,
            **current_request_info(),
        }
    )


#: The longest ref a message echoes back.
_REF_ECHO_MAX = 80


@dataclass(frozen=True, slots=True)
class MeetingRef:
    """A parsed ``meeting:KEY/<n>`` ref, with the passage of a ``#p<number>`` anchor when there is one."""

    project_key: str
    number: int
    passage: int | None = None

    @property
    def text(self) -> str:
        """The ref without its anchor, as the tools print it."""
        return meeting_ref(self.project_key, self.number)


def stamped(moment: datetime, user: User) -> str:
    """``2026-12-03 17:00 Asia/Bangkok``: *moment* to the minute in *user*'s time zone (else UTC), named."""
    if moment.tzinfo is None:  # stored values are UTC; a naive one must not read as the server's zone
        moment = moment.replace(tzinfo=UTC)
    zone = recipient_timezone(user.timezone)
    name = str(getattr(zone, "key", None) or "UTC")
    return f"{moment.astimezone(zone).strftime('%Y-%m-%d %H:%M')} {name}"


def _echo(ref: str) -> str:
    """*ref* as an error message may repeat it: one line, cut short."""
    text = one_line(ref.strip())
    return text if len(text) <= _REF_ECHO_MAX else text[: _REF_ECHO_MAX - 3] + "..."


def _invalid_ref(ref: str) -> ValidationError:
    return ValidationError(
        message=f"Invalid meeting ref '{_echo(ref or '')}'. Use meeting:KEY/<number>, e.g. meeting:ACME/12 "
        "(a passage: meeting:ACME/12#p34)",
        field="ref",
    )


def _parse_meeting_ref(ref: str, *, anchor_allowed: bool = False) -> MeetingRef:
    """``meeting:ACME/12``, or with *anchor_allowed* ``meeting:ACME/12#p34`` (any case); else ``ValidationError``.

    Read by the item-type registry's grammar (``entity_link_types.parse_item_ref``).
    """
    if not anchor_allowed and "#" in (ref or ""):
        raise ValidationError(
            message=f"A passage anchor has no meaning here: give the meeting alone, meeting:KEY/<number> "
            f"(not '{_echo(ref)}')",
            field="ref",
        )
    try:
        parsed = parse_item_ref(ref or "")
    except RefError:
        raise _invalid_ref(ref) from None
    if parsed.type != MEETING or parsed.project_key is None:
        raise _invalid_ref(ref)
    return MeetingRef(parsed.project_key, parsed.key, parsed.anchor.number if parsed.anchor is not None else None)


def _meeting_not_found(ref: str) -> NotFoundError:
    """The one answer for a meeting the caller may not open, or that does not exist: names only the ref given."""
    return NotFoundError(f"Meeting '{_echo(ref)}' not found")


async def _get_project(session: AsyncSession, user: User, key: str) -> Project:
    """Resolve project *key* for *user*, or raise ``NotFoundError``.

    A key that names no project and a project *user* cannot reach (private
    without membership, outside the API key's limit) get the same message,
    built from the key as the caller wrote it: echoing the stored key would
    reveal that the project exists, or what a retired key was renamed to.
    """
    try:
        project = await _project_svc.get_readable_by_key(session, key, user)
    except NotFoundError:
        raise NotFoundError(f"Project '{key}' not found") from None
    return project


async def _require_permission(
    session: AsyncSession,
    user: User,
    project_id: int,
    permission: str | Permission,
) -> None:
    """Raise unless *user* holds *permission* in project *project_id*.

    A project the user cannot reach at all (private without membership, or
    outside the API key's limit) is "not found", so a refusal does not reveal
    which private projects exist (ADR-0004). Only a reachable project answers
    with a permission error.
    """
    project = await session.get(Project, project_id)
    if project is None:
        raise NotFoundError("Project not found")
    try:
        await _project_svc.require_project_access(session, project, user)
    except NotFoundError:
        # Callers resolve the project with _get_project first; this is a
        # backstop, so it names no key at all.
        raise NotFoundError("Project not found") from None
    if not await check_permission(user, project_id, permission, session):
        await _record_denied(session, user, project_id, str(permission))
        raise PermissionDeniedError(f"Permission '{permission}' denied for this project")


async def _record_denied(session: AsyncSession, user: User, project_id: int, permission: str) -> None:
    """Audit a refused tool call as ``access_denied``, naming its agent session and key; throttled.

    Through ``audit_throttle`` (one row a minute per account, key, project and permission, repeats
    counted), so an agent retrying in a loop cannot flood the log. Never raises.
    """
    from specivo.services import acting_principal, audit_throttle

    principal = acting_principal.principal_for(user.id)
    key_id = principal.api_key_id if principal is not None else None
    details: dict[str, Any] = {"source": "mcp", "permission": permission, "api_key_id": key_id}
    if principal is not None and principal.acts_for_someone_else:
        details["on_behalf_of"] = principal.on_behalf_of_id
    await audit_throttle.write(
        session,
        f"{AuditEvent.ACCESS_DENIED}:mcp:{user.id}:{key_id or '-'}:{project_id}:{permission}",
        AuditEvent.ACCESS_DENIED,
        user_id=user.id,
        project_id=project_id,
        permission=permission,
        agent_session_id=agent_session_id_var.get(),
        details=details,
    )


async def _require_read_permission(session: AsyncSession, user: User, project_id: int, permission: Permission) -> None:
    """:func:`_require_permission` for a read gated on a write *permission*: an agent's person needs it too.

    ``agent_read_guard.require``: the person's refusal is audited and answers
    "may not see this".
    """
    await _require_permission(session, user, project_id, permission)
    await agent_read_guard.require(session, user, permission, project_id)


def _extract_section(text: str, search: str) -> str | None:
    """Extract the paragraph/section containing ``search``.

    Splits on double-newline (paragraph break) or markdown headings
    and returns the matching block plus its heading context.
    """
    if search not in text:
        return None

    # Split into sections by markdown headings or double newlines

    # Split on lines that start with ## (markdown heading) keeping the delimiter
    parts = re.split(r"(?=^## )", text, flags=re.MULTILINE)
    if len(parts) <= 1:
        # Fall back to paragraph split
        parts = text.split("\n\n")

    for part in parts:
        if search in part:
            return part.strip()

    return None


def _matched_text_lines(text: str, search: str | None, heading: str, label: str) -> list[str]:
    """*text* (or its section matching *search*) as a content block *label*, after a *heading* line."""
    shown = text
    if search and text:
        section = _extract_section(text, search)
        if section is not None:
            shown, heading = section, f"{heading} (section matching '{one_line(search)}')"
        else:
            heading = f"{heading} ('{one_line(search)}' not found in text)"
    return ["", f"{heading}:", *(content(shown, label) or ["(empty)"])]
