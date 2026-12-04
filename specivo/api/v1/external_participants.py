"""External participants API: the named people without an account that meetings of a project list.

Under ``/projects/{key}/external-participants/``. Part of the meetings
module: with it off, or without ``view_meetings``, every route answers 404.
Listing needs ``view_meetings``; creating, editing and deleting need
``manage_meetings`` (403 otherwise). People who appear only in meetings the
caller may not open are left out of lists and reads, and cannot be changed
or deleted by them (404); see ``external_participant_service``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import DEFAULT_PAGE_LIMIT
from specivo.core.database import DB_SESSION
from specivo.core.security import get_current_user
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.common import PaginatedResponse
from specivo.schemas.meeting import ExternalParticipantCreate, ExternalParticipantOut, ExternalParticipantUpdate
from specivo.services.external_participant_service import SEARCH_LIMIT_MAX, ExternalParticipantService
from specivo.services.meeting_access import guard, require_access
from specivo.services.permission_service import Permission
from specivo.services.project_service import ProjectService

router = APIRouter(tags=["meetings"])
_projects = ProjectService()
_service = ExternalParticipantService()

_BASE = "/projects/{project_key}/external-participants"


async def _project(db: AsyncSession, project_key: str, user: User, permission: Permission, request: Request) -> Project:
    project = await _projects.get_by_key(db, project_key.upper())
    await _projects.require_project_access(db, project, user)
    await require_access(db, user, project, permission, request=request)
    if permission is not Permission.VIEW_MEETINGS:
        await guard(db, user, permission, project.id)
    return project


@router.get(f"{_BASE}/", response_model=PaginatedResponse[ExternalParticipantOut])
async def list_external_participants(
    project_key: str,
    request: Request,
    q: str | None = Query(None, max_length=200, description="Part of the name, any case"),
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=SEARCH_LIMIT_MAX),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PaginatedResponse[ExternalParticipantOut]:
    project = await _project(db, project_key, current_user, Permission.VIEW_MEETINGS, request)
    rows, total = await _service.list_for_project(db, project.id, current_user, q, offset, limit)
    items = [ExternalParticipantOut.model_validate(row) for row in rows]
    return PaginatedResponse[ExternalParticipantOut](total_count=total, offset=offset, limit=limit, items=items)


@router.post(f"{_BASE}/", response_model=ExternalParticipantOut, status_code=status.HTTP_201_CREATED)
async def create_external_participant(
    project_key: str,
    data: ExternalParticipantCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ExternalParticipantOut:
    project = await _project(db, project_key, current_user, Permission.MANAGE_MEETINGS, request)
    row = await _service.create(db, project.id, data, current_user)
    return ExternalParticipantOut.model_validate(row)


@router.get(f"{_BASE}/{{participant_id}}/", response_model=ExternalParticipantOut)
async def get_external_participant(
    project_key: str,
    participant_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ExternalParticipantOut:
    project = await _project(db, project_key, current_user, Permission.VIEW_MEETINGS, request)
    return ExternalParticipantOut.model_validate(await _service.get(db, project.id, participant_id, current_user))


@router.patch(f"{_BASE}/{{participant_id}}/", response_model=ExternalParticipantOut)
async def update_external_participant(
    project_key: str,
    participant_id: int,
    data: ExternalParticipantUpdate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> ExternalParticipantOut:
    project = await _project(db, project_key, current_user, Permission.MANAGE_MEETINGS, request)
    row = await _service.get(db, project.id, participant_id, current_user, to_change=True, rename_to=data.name)
    row = await _service.update(db, row, data, current_user)
    return ExternalParticipantOut.model_validate(row)


@router.delete(f"{_BASE}/{{participant_id}}/", status_code=status.HTTP_204_NO_CONTENT)
async def delete_external_participant(
    project_key: str,
    participant_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> Response:
    project = await _project(db, project_key, current_user, Permission.MANAGE_MEETINGS, request)
    row = await _service.get(db, project.id, participant_id, current_user, to_change=True)
    await _service.delete(db, row)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
