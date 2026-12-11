"""Admin web action on an agent's issues its person may not see (the user page, "Works for").

An agent reads only what the person it works for may see. After a move, issues
still assigned to it that the new person may not see are out of its reach;
the user page lists them (``AgentOwnerService.hidden_assigned_issues``) and
this action clears their assignee.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.models.user import User
from specivo.services.agent_owner_service import AgentOwnerService
from specivo.web.pages.admin import _target_or_404, _user_page_redirect, require_admin_session

router = APIRouter(tags=["web-admin"], include_in_schema=False)


@router.post("/admin/users/{user_id}/works-for/unassign-hidden/", response_model=None)
async def admin_unassign_hidden_issues(
    user_id: int,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
) -> RedirectResponse:
    """Clear the assignee of the issues assigned to an agent that the person it works for may not see."""
    target = await _target_or_404(db, user_id)
    await AgentOwnerService().unassign_hidden_issues(db, target, actor=user)
    await db.commit()
    return _user_page_redirect(user_id, "works_for_unassigned")
