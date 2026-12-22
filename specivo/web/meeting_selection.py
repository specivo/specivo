"""What the meeting page needs for the selection toolbar, the passage markers and the outcomes tab.

The reads live in services (``meeting_citations``, the permission checks);
this module gathers them for the templates. Every action is checked again by
its REST route: the page only leaves out what the reader could not do.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from specivo.conversations import api as conversations
from specivo.core.lookup_cache import get_lookups
from specivo.models.meeting import VISIBILITY_PARTICIPANTS
from specivo.services import decision_access
from specivo.services.meeting_citations import meeting_citations
from specivo.services.permission_service import Permission, check_permission
from specivo.web.meeting_citation_view import (
    action_assignees,
    is_pending,
    provenance_label,
    selection_actions,
)

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.project import Project
    from specivo.models.user import User
    from specivo.schemas.meeting import MeetingOut
    from specivo.web.meeting_citation_view import SelectionActions


async def actions_for(
    db: AsyncSession, request: Request, user: User, project: Project, *, manage: bool
) -> SelectionActions:
    """The selection toolbar's actions *user* is offered in *project*."""
    add_issues = await check_permission(user, project.id, Permission.ADD_ISSUES, db, request)
    decide = await decision_access.can_manage(db, user, project.id)
    return selection_actions(manage=manage, add_issues=add_issues, decide=decide)


async def markers_context(db: AsyncSession, meeting: Meeting, user: User) -> dict[str, Any]:
    """The citations of the transcript's passages, and the helpers their markers use."""
    return {
        "citations": await meeting_citations(db, meeting, user),
        "provenance_label": provenance_label,
        "is_pending": is_pending,
    }


async def selection_context(
    db: AsyncSession,
    request: Request,
    user: User,
    project: Project,
    meeting: Meeting,
    out: MeetingOut,
    *,
    manage: bool,
) -> dict[str, Any]:
    """The toolbar's actions and what its dialogs offer: trackers, the assignees of an action item, the copy default."""
    actions = await actions_for(db, request, user, project, manage=manage)
    lookups = await get_lookups(db) if actions.issue or manage else None
    restricted = meeting.visibility == VISIBILITY_PARTICIPANTS
    # A meeting with a redaction never has its words copied into an issue (the service ignores copy_quote).
    redacted = actions.issue and await conversations.has_redactions(db, meeting.conversation_id)
    return {
        "actions": actions,
        "trackers": list(lookups.trackers) if lookups is not None else [],
        "assignees": action_assignees(out) if actions.action_item else [],
        # The quote is copied by default only where the issue's readers are the meeting's (the service's default).
        "copy_quote_default": not restricted and not project.is_public and not redacted,
        "meeting_restricted": restricted,
        "meeting_redacted": redacted,
    }
