"""Meeting outcomes API: passages marked as a decision, and a meeting's action items.

Under ``/projects/{key}/meetings/{n}/`` (a meeting is found as on every
meetings route, ``meeting_lookup.find_meeting``: 404 for a meeting the caller
may not open, for an agent also one its person may not open):

- ``POST decisions/``: record a decision of the meeting's project decided
  in a selection of its passages (``DecisionCreate`` without ``source``,
  with ``excerpt_id`` or ``parts``); ``manage_decisions`` (403). Answers the
  decision as ``GET /projects/{key}/decisions/{n}/`` does.
- ``GET action-items/`` (``?state=open|done|dropped``): the meeting's items.
- ``POST action-items/``: create one (``text``, a selection: ``excerpt_id``
  or ``parts``, or neither for the whole meeting; ``assignee_id`` or
  ``assignee_external_id``, ``due_date``);
  ``manage_meetings`` (403).
- ``PATCH action-items/{id}/``, ``DELETE action-items/{id}/``: change (text,
  assignee, due day, ``status`` ``open``, ``done`` or ``dropped``), delete;
  ``manage_meetings``.
- ``POST action-items/{id}/issue/``: an issue from the item;
  ``manage_meetings`` and ``add_issues`` (403); 422
  ``action_item_has_issue`` for an item that has one.

And ``GET /projects/{key}/action-items/`` (``?state=``, ``?series_id=``,
paged): the items of the project's meetings the caller may open; needs
``view_meetings`` (404 otherwise, as for the meetings list).

See ``specivo.services.meeting_action_item_service`` and ``meeting_action_item_reads``.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from specivo.core.database import DB_SESSION
from specivo.core.security import get_current_user
from specivo.models.meeting import Meeting
from specivo.models.meeting_action_item import MeetingActionItem
from specivo.models.user import User
from specivo.schemas.common import PaginatedResponse
from specivo.schemas.decision import DecisionOut, PassageDecisionCreate
from specivo.schemas.meeting_action_item import (
    ActionItemCreate,
    ActionItemIssueCreate,
    ActionItemIssueResult,
    ActionItemOut,
    ActionItemUpdate,
)
from specivo.services import meeting_action_item_reads
from specivo.services.decision_views import decisions_out
from specivo.services.meeting_access import require_access
from specivo.services.meeting_action_item_service import MeetingActionItemService
from specivo.services.meeting_lookup import find_meeting
from specivo.services.passage_link_service import PassageLinkService
from specivo.services.permission_service import Permission
from specivo.services.project_service import ProjectService

router = APIRouter(tags=["meetings"])
_items = MeetingActionItemService()
_links = PassageLinkService()
_projects = ProjectService()

_BASE = "/projects/{project_key}/meetings/{number}"
State = Literal["open", "done", "dropped"]


async def _meeting(
    db: AsyncSession, project_key: str, number: int, user: User, permission: Permission, request: Request
) -> Meeting:
    _project, meeting = await find_meeting(db, project_key, number, user, permission, request=request)
    return meeting


async def _item_out(db: AsyncSession, item: MeetingActionItem, reader: User) -> ActionItemOut:
    return (await meeting_action_item_reads.items_out(db, reader, [item]))[0]


@router.post(f"{_BASE}/decisions/", response_model=DecisionOut, status_code=status.HTTP_201_CREATED)
async def mark_passage_decision(
    project_key: str,
    number: int,
    data: PassageDecisionCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> DecisionOut:
    """Record a decision decided in a selection of the meeting's passages; 403 without ``manage_decisions``."""
    _project, meeting = await find_meeting(
        db, project_key, number, current_user, Permission.VIEW_MEETINGS, request=request, audit_reads=True
    )
    decision = await _links.mark_decision(db, meeting, data, current_user)
    return (await decisions_out(db, current_user, [decision]))[0]


@router.get(f"{_BASE}/action-items/", response_model=list[ActionItemOut])
async def list_action_items(
    project_key: str,
    number: int,
    request: Request,
    state: State | None = Query(None, description="Only items that read as this: open, done or dropped"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[ActionItemOut]:
    """The meeting's action items, oldest first."""
    meeting = await _meeting(db, project_key, number, current_user, Permission.VIEW_MEETINGS, request)
    return await meeting_action_item_reads.for_meeting(db, meeting, current_user, state)


@router.post(f"{_BASE}/action-items/", response_model=ActionItemOut, status_code=status.HTTP_201_CREATED)
async def create_action_item(
    project_key: str,
    number: int,
    data: ActionItemCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ActionItemOut:
    """An action item of the meeting, from a selection of passages (``excerpt_id``, ``parts``) or for all of it."""
    meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    item = await _items.create(db, meeting, data, current_user)
    return await _item_out(db, item, current_user)


@router.patch(f"{_BASE}/action-items/{{item_id}}/", response_model=ActionItemOut)
async def update_action_item(
    project_key: str,
    number: int,
    item_id: int,
    data: ActionItemUpdate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ActionItemOut:
    """Change an action item: text, assignee, due day, or ``status`` (``open``, ``done``, ``dropped``)."""
    meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    item = await _items.update(db, meeting, item_id, data, current_user)
    return await _item_out(db, item, current_user)


@router.delete(f"{_BASE}/action-items/{{item_id}}/", status_code=status.HTTP_204_NO_CONTENT)
async def delete_action_item(
    project_key: str,
    number: int,
    item_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Delete an action item; an issue made from it stays."""
    meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    await _items.delete(db, meeting, item_id, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    f"{_BASE}/action-items/{{item_id}}/issue/",
    response_model=ActionItemIssueResult,
    status_code=status.HTTP_201_CREATED,
)
async def create_action_item_issue(
    project_key: str,
    number: int,
    item_id: int,
    data: ActionItemIssueCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ActionItemIssueResult:
    """An issue from the action item (subject from its text, its assignee and due day); 403 without ``add_issues``."""
    meeting = await _meeting(db, project_key, number, current_user, Permission.MANAGE_MEETINGS, request)
    issue, item = await _items.create_issue(db, meeting, item_id, data, current_user)
    out = await _item_out(db, item, current_user)
    url = out.issue.url if out.issue is not None else ""
    return ActionItemIssueResult(issue_ref=issue.display_key, issue_id=issue.id, url=url, item=out)


@router.get("/projects/{project_key}/action-items/", response_model=PaginatedResponse[ActionItemOut])
async def list_project_action_items(
    project_key: str,
    request: Request,
    state: State | None = Query(None, description="Only items that read as this: open, done or dropped"),
    series_id: int | None = Query(None, gt=0, description="Only the items of this meeting series' meetings"),
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PaginatedResponse[ActionItemOut]:
    """A page of the action items of the project's meetings the caller may open, newest meeting first."""
    project = await _projects.get_by_key(db, project_key.upper())
    await _projects.require_project_access(db, project, current_user)
    await require_access(db, current_user, project, request=request)
    items, total = await meeting_action_item_reads.for_project(
        db, project, current_user, state=state, series_id=series_id, offset=offset, limit=limit
    )
    return PaginatedResponse[ActionItemOut](total_count=total, offset=offset, limit=limit, items=items)
