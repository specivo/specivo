"""Admin REST: an agent's issues its person may not see.

An agent reads only what the person it works for may see. After a move, issues
still assigned to it that the new person may not see are out of its reach.
Signed-in administrators only, like the user page that lists them.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin import require_admin_session_api
from specivo.api.v1.admin.users import _get_user_or_404
from specivo.core.database import DB_SESSION
from specivo.models.issue import Issue
from specivo.models.user import User
from specivo.services.agent_owner_service import AgentOwnerService

router = APIRouter(tags=["admin-users"])


class HiddenAssignedIssue(BaseModel):
    """An issue assigned to an agent that the person it works for may not see."""

    key: str
    subject: str
    is_private: bool


class HiddenAssignedIssues(BaseModel):
    """Body of the agent's hidden-issues endpoints."""

    issues: list[HiddenAssignedIssue] = Field(
        description="Issues assigned to the agent that its person may not see; the agent cannot open them either."
    )
    unassigned: list[str] = Field(default_factory=list, description="Keys of the issues just unassigned (POST).")


@router.get(
    "/admin/users/{user_id}/works-for/hidden-issues/",
    response_model=HiddenAssignedIssues,
    summary="Issues assigned to an agent that its person may not see (admin signed in only)",
)
async def list_hidden_assigned_issues(
    user_id: int,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: AsyncSession = DB_SESSION,
) -> HiddenAssignedIssues:
    """An agent reads only what its person may see: after a move, these issues are out of its reach."""
    target = await _get_user_or_404(db, user_id)
    issues = await AgentOwnerService.hidden_assigned_issues(db, target)
    return HiddenAssignedIssues(issues=[_hidden_issue(issue) for issue in issues])


@router.post(
    "/admin/users/{user_id}/works-for/hidden-issues/unassign/",
    response_model=HiddenAssignedIssues,
    summary="Unassign an agent from the issues its person may not see (admin signed in only)",
)
async def unassign_hidden_assigned_issues(
    user_id: int,
    admin: Annotated[User, Depends(require_admin_session_api)],
    db: AsyncSession = DB_SESSION,
) -> HiddenAssignedIssues:
    """Each change goes into the issue's history as the administrator's edit; ``issues`` is what is left."""
    target = await _get_user_or_404(db, user_id)
    unassigned = await AgentOwnerService().unassign_hidden_issues(db, target, actor=admin)
    await db.commit()
    left = await AgentOwnerService.hidden_assigned_issues(db, target)
    return HiddenAssignedIssues(issues=[_hidden_issue(issue) for issue in left], unassigned=unassigned)


def _hidden_issue(issue: Issue) -> HiddenAssignedIssue:
    return HiddenAssignedIssue(key=issue.display_key, subject=issue.subject, is_private=issue.is_private)
