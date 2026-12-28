"""Reports about conversations with clients (``specivo.services.conversation_reports``).

Both need ``view_conversations`` and ``view_issues`` in the project; without
either it is 404, like a project that does not exist. They count only chats
the caller may open and issues they may see.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.security import get_current_user
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.conversation_report import ClientActivityReport, ConversationRequestReport
from specivo.services import client_access, conversation_reports
from specivo.services.conversation_lookup import find_project

router = APIRouter(tags=["conversations"])

Caller = Annotated[User, Depends(get_current_user)]
_FIRST_DAY, _LAST_DAY = date(2000, 1, 1), date(2100, 1, 1)


async def _project(project_key: str, request: Request, caller: Caller, db: AsyncSession = DB_SESSION) -> Project:
    await client_access.project_for_reader(db, caller, project_key)
    return await find_project(db, project_key, caller, request=request)


Readable = Annotated[Project, Depends(_project)]


@router.get("/projects/{project_key}/reports/conversation-requests/", response_model=ConversationRequestReport)
async def conversation_requests(
    project: Readable,
    caller: Caller,
    first: Annotated[
        date | None, Query(alias="from", ge=_FIRST_DAY, le=_LAST_DAY, description="First day; 30 days by default")
    ] = None,
    last: Annotated[
        date | None, Query(alias="to", ge=_FIRST_DAY, le=_LAST_DAY, description="Last day; today by default")
    ] = None,
    db: AsyncSession = DB_SESSION,
) -> ConversationRequestReport:
    """Requests by client and by assignee: those that wait now, and how those that began in the period went."""
    return await conversation_reports.request_report(db, project, caller, first, last)


@router.get("/projects/{project_key}/reports/client-activity/", response_model=ClientActivityReport)
async def client_activity(
    project: Readable,
    caller: Caller,
    days: Annotated[
        int, Query(ge=1, le=conversation_reports.MAX_ACTIVITY_DAYS, description="How many days back from now")
    ] = conversation_reports.DEFAULT_ACTIVITY_DAYS,
    db: AsyncSession = DB_SESSION,
) -> ClientActivityReport:
    """Changes of each client's issues against the messages in its chats; ``silent``: only the issues moved."""
    return await conversation_reports.client_activity(db, project, caller, days)
