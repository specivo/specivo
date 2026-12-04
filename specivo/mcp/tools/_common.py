"""Shared helpers for the MCP tool implementations: service instances, audit logging, project access.

The ``_*`` tool functions in this package accept an explicit ``session`` and
``user``, delegate to the service layer, and return a formatted string. The
MCP ``@mcp.tool()`` wrappers in ``specivo.mcp.register`` resolve auth and
session, then call them.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, PermissionDeniedError, ValidationError
from specivo.mcp.client_context import agent_session_id_var
from specivo.models.agent_session import AgentSession
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.entity_link_service import EntityLinkService
from specivo.services.issue_service import IssueService
from specivo.services.journal_service import JournalService
from specivo.services.meeting_visibility import parse_meeting_ref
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
) -> None:
    """Log an MCP tool call, with where the call came from when the request's audit context reaches it.

    A call that names a project (``project_key`` in *details*) without *project_id* gets that
    project's id, so the row shows on the project's agent session timeline.

    The row names the agent session of the call (``agent_session_id_var``),
    and that session's ``tool_call_count`` goes up by one in the same
    transaction, so a tool call that rolls back is neither logged nor counted.
    """
    log_details = {"tool": tool_name, "source": "mcp"}
    if details:
        log_details.update(details)
    if project_id is None and isinstance(log_details.get("project_key"), str):
        # A call in a project names it on the row, so the project's agent session timeline shows it.
        project_id = await session.scalar(
            select(Project.id).where(func.upper(Project.key) == log_details["project_key"].strip().upper())
        )
    agent_session_id = agent_session_id_var.get()
    log = bounded_log(
        {
            "event_type": str(event_type),
            "user_id": user.id,
            "project_id": project_id,
            "agent_session_id": agent_session_id,
            "details": log_details,
            **current_request_info(),
        }
    )
    session.add(log)
    if agent_session_id is not None:
        await session.execute(
            update(AgentSession)
            .where(AgentSession.id == agent_session_id)
            .values(tool_call_count=AgentSession.tool_call_count + 1)
            .execution_options(synchronize_session=False)
        )
    await session.flush()


def _one_line(text: str) -> str:
    """*text* with control characters, line breaks and format characters replaced by spaces.

    Names and titles are stored as people typed them (file names, display
    names, status names); one holding a line break could otherwise forge
    further lines of a tool's listing.
    """
    return "".join(" " if _hidden_char(ch) else ch for ch in text)


#: Format characters kept: the zero-width joiner, which emoji sequences need.
_KEPT_FORMAT = frozenset({"\u200d"})


def _hidden_char(ch: str) -> bool:
    """Control characters, line and paragraph separators, and format characters (bidi overrides, zero-width)."""
    category = unicodedata.category(ch)
    return category in ("Cc", "Zl", "Zp") or (category == "Cf" and ch not in _KEPT_FORMAT)


#: A passage anchor after a meeting ref: ``#p34``.
_PASSAGE_ANCHOR = re.compile(r"^p(\d{1,9})$", re.IGNORECASE)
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
        return f"meeting:{self.project_key}/{self.number}"


def _echo(ref: str) -> str:
    """*ref* as an error message may repeat it: one line, cut short."""
    text = _one_line(ref.strip())
    return text if len(text) <= _REF_ECHO_MAX else text[: _REF_ECHO_MAX - 3] + "..."


def _invalid_ref(ref: str) -> ValidationError:
    return ValidationError(
        message=f"Invalid meeting ref '{_echo(ref or '')}'. Use meeting:KEY/<number>, e.g. meeting:ACME/12 "
        "(a passage: meeting:ACME/12#p34)",
        field="ref",
    )


def _passage_anchor(ref: str, anchor: str, *, allowed: bool) -> int:
    """The passage number of an anchor (``p34``); refused where an anchor means nothing, or when malformed."""
    if not allowed:
        raise ValidationError(
            message=f"A passage anchor has no meaning here: give the meeting alone, meeting:KEY/<number> "
            f"(not '{_echo(ref)}')",
            field="ref",
        )
    match = _PASSAGE_ANCHOR.match(anchor.strip())
    if match is None or int(match.group(1)) < 1:
        raise _invalid_ref(ref)
    return int(match.group(1))


def _parse_meeting_ref(ref: str, *, anchor_allowed: bool = False) -> MeetingRef:
    """``meeting:ACME/12``, or with *anchor_allowed* ``meeting:ACME/12#p34`` (any case); else ``ValidationError``."""
    base, sep, anchor = (ref or "").partition("#")
    passage = _passage_anchor(ref, anchor, allowed=anchor_allowed) if sep else None
    parsed = parse_meeting_ref(base)
    if parsed is None:
        raise _invalid_ref(ref)
    return MeetingRef(parsed[0], parsed[1], passage)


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
        project = await _project_svc.get_by_key(session, key)
        await _project_svc.require_project_access(session, project, user)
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
        raise PermissionDeniedError(f"Permission '{permission}' denied for this project")


def _extract_section(text: str, search: str) -> str | None:
    """Extract the paragraph/section containing ``search``.

    Splits on double-newline (paragraph break) or markdown headings
    and returns the matching block plus its heading context.
    """
    if search not in text:
        return None

    # Split into sections by markdown headings or double newlines
    import re

    # Split on lines that start with ## (markdown heading) keeping the delimiter
    parts = re.split(r"(?=^## )", text, flags=re.MULTILINE)
    if len(parts) <= 1:
        # Fall back to paragraph split
        parts = text.split("\n\n")

    for part in parts:
        if search in part:
            return part.strip()

    return None
