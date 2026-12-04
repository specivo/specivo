"""Sprints API — CRUD, lifecycle, board, and backlog endpoints scoped to a project."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.core.security import get_current_user
from specivo.models.project import Project
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.schemas.sprint import BurndownOut, SprintCompleteRequest, SprintCreate, SprintOut, SprintUpdate
from specivo.services import agent_write_guard
from specivo.services.api_key_scope import admin_reaches
from specivo.services.permission_service import Permission, check_permission
from specivo.services.project_service import ProjectService
from specivo.services.sprint_service import SprintService

router = APIRouter(tags=["sprints"])
_project_service = ProjectService()
_sprint_service = SprintService()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _get_project(project_key: str, user: User, db: AsyncSession) -> Project:
    """Resolve a project by key; raises NotFoundError if missing or inaccessible."""
    project = await _project_service.get_by_key(db, project_key.upper())
    await _project_service.require_project_access(db, project, user)
    return project


async def _require_manage_sprints(
    project: Project,
    user: User,
    db: AsyncSession,
) -> None:
    """Raise 403 if user lacks manage_sprints on *project*, or its person does (an agent)."""
    if not await check_permission(user, project.id, Permission.MANAGE_SPRINTS, db):
        raise PermissionDeniedError("You do not have permission to manage sprints")
    await agent_write_guard.project_setup_write(db, user, Permission.MANAGE_SPRINTS, project.id)


async def _require_view_issues(
    project: Project,
    user: User,
    db: AsyncSession,
) -> None:
    """Raise 403 if user lacks view_issues on *project*."""
    if admin_reaches(user, project.id):
        return
    allowed = await check_permission(user, project.id, Permission.VIEW_ISSUES, db)
    if not allowed:
        raise PermissionDeniedError("You do not have permission to view issues")


async def _sprints_out(db: AsyncSession, sprints: list[Sprint], reader: User) -> list[SprintOut]:
    """Serialize *sprints* with each velocity snapshot as *reader* may see it.

    The stored snapshot keeps the ids of every issue it counted, hidden ones
    included; readers get only the counts of the issues they may see
    (``SprintService.velocity_for``), never the ids.
    """
    velocity = await _sprint_service.velocity_for(db, sprints, reader)
    return [
        SprintOut.model_validate(sprint).model_copy(update={"velocity_snapshot": velocity[sprint.id]})
        for sprint in sprints
    ]


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post(
    "/projects/{project_key}/sprints/",
    response_model=SprintOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_sprint(
    project_key: str,
    data: SprintCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SprintOut:
    project = await _get_project(project_key, current_user, db)
    await _require_manage_sprints(project, current_user, db)
    sprint = await _sprint_service.create(db, project, data)
    return (await _sprints_out(db, [sprint], current_user))[0]


@router.get(
    "/projects/{project_key}/sprints/",
    response_model=list[SprintOut],
)
async def list_sprints(
    project_key: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[SprintOut]:
    project = await _get_project(project_key, current_user, db)
    await _require_view_issues(project, current_user, db)
    sprints = await _sprint_service.list_for_project(db, project.id)
    return await _sprints_out(db, sprints, current_user)


@router.get(
    "/projects/{project_key}/sprints/search/",
)
async def search_sprints(
    project_key: str,
    q: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[dict]:
    """Autocomplete search for the sprints an issue may be put in.

    Completed sprints are left out, since they take no new issues; list them
    with ``GET .../sprints/``. Empty/missing ``q`` returns the 10 most recent
    active or planned sprints. Non-empty ``q`` performs a case-insensitive
    substring match on name, capped at ``limit``.
    Requires ``view_issues`` on the project.
    """
    project = await _get_project(project_key, current_user, db)
    await _require_view_issues(project, current_user, db)
    sprints = await _sprint_service.search_for_project(db, project.id, q, limit=limit)
    return [
        {
            "id": s.id,
            "name": s.name,
            "status": s.status,
            "start_date": s.start_date.isoformat() if s.start_date else None,
            "end_date": s.end_date.isoformat() if s.end_date else None,
        }
        for s in sprints
    ]


@router.get(
    "/projects/{project_key}/sprints/{sprint_id}/burndown/",
    response_model=BurndownOut,
)
async def get_burndown(
    project_key: str,
    sprint_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> BurndownOut:
    project = await _get_project(project_key, current_user, db)
    await _require_view_issues(project, current_user, db)
    sprint = await _sprint_service.get_by_id(db, sprint_id)
    if sprint.project_id != project.id:
        raise NotFoundError(f"Sprint {sprint_id} not found in project '{project.key}'")
    data = await _sprint_service.burndown_data(db, sprint, current_user)
    return BurndownOut(
        total_estimated_hours=data["total_estimated_hours"],
        completed_hours=data["completed_hours"],
        data_points=[
            {
                "date": p["date"],
                "remaining_hours": p["remaining"],
                "ideal_remaining": p["ideal"],
            }
            for p in data["data_points"]
        ],
    )


@router.get(
    "/projects/{project_key}/sprints/{sprint_id}/",
    response_model=SprintOut,
)
async def get_sprint(
    project_key: str,
    sprint_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SprintOut:
    project = await _get_project(project_key, current_user, db)
    await _require_view_issues(project, current_user, db)
    sprint = await _sprint_service.get_by_id(db, sprint_id)
    if sprint.project_id != project.id:
        raise NotFoundError(f"Sprint {sprint_id} not found in project '{project.key}'")
    return (await _sprints_out(db, [sprint], current_user))[0]


@router.patch(
    "/projects/{project_key}/sprints/{sprint_id}/",
    response_model=SprintOut,
)
async def update_sprint(
    project_key: str,
    sprint_id: int,
    data: SprintUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SprintOut:
    project = await _get_project(project_key, current_user, db)
    await _require_manage_sprints(project, current_user, db)
    sprint = await _sprint_service.get_by_id(db, sprint_id)
    if sprint.project_id != project.id:
        raise NotFoundError(f"Sprint {sprint_id} not found in project '{project.key}'")
    sprint = await _sprint_service.update(db, sprint, data)
    return (await _sprints_out(db, [sprint], current_user))[0]


@router.delete(
    "/projects/{project_key}/sprints/{sprint_id}/",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_sprint(
    project_key: str,
    sprint_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> None:
    project = await _get_project(project_key, current_user, db)
    await _require_manage_sprints(project, current_user, db)
    sprint = await _sprint_service.get_by_id(db, sprint_id)
    if sprint.project_id != project.id:
        raise NotFoundError(f"Sprint {sprint_id} not found in project '{project.key}'")
    await _sprint_service.delete(db, sprint)


@router.post(
    "/projects/{project_key}/sprints/{sprint_id}/start/",
    response_model=SprintOut,
)
async def start_sprint(
    project_key: str,
    sprint_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SprintOut:
    project = await _get_project(project_key, current_user, db)
    await _require_manage_sprints(project, current_user, db)
    sprint = await _sprint_service.get_by_id(db, sprint_id)
    if sprint.project_id != project.id:
        raise NotFoundError(f"Sprint {sprint_id} not found in project '{project.key}'")
    sprint = await _sprint_service.start_sprint(db, sprint, current_user)
    return (await _sprints_out(db, [sprint], current_user))[0]


@router.post(
    "/projects/{project_key}/sprints/{sprint_id}/complete/",
    response_model=SprintOut,
)
async def complete_sprint(
    project_key: str,
    sprint_id: int,
    data: SprintCompleteRequest | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SprintOut:
    project = await _get_project(project_key, current_user, db)
    await _require_manage_sprints(project, current_user, db)
    sprint = await _sprint_service.get_by_id(db, sprint_id)
    if sprint.project_id != project.id:
        raise NotFoundError(f"Sprint {sprint_id} not found in project '{project.key}'")
    move_to = data.move_incomplete_to_sprint_id if data else None
    sprint = await _sprint_service.complete_sprint(db, sprint, current_user, move_to_sprint_id=move_to)
    return (await _sprints_out(db, [sprint], current_user))[0]


@router.get(
    "/projects/{project_key}/sprints/{sprint_id}/board/",
)
async def get_board(
    project_key: str,
    sprint_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> dict:
    project = await _get_project(project_key, current_user, db)
    await _require_view_issues(project, current_user, db)
    sprint = await _sprint_service.get_by_id(db, sprint_id)
    if sprint.project_id != project.id:
        raise NotFoundError(f"Sprint {sprint_id} not found in project '{project.key}'")
    board = await _sprint_service.board_data(db, sprint, current_user)
    # Serialize issues to dicts for JSON response
    result: dict[str, list[dict]] = {}
    for status_name, issues in board.items():
        result[status_name] = [{"id": i.id, "subject": i.subject, "status_id": i.status_id} for i in issues]
    return result


@router.get(
    "/projects/{project_key}/backlog/",
)
async def get_backlog(
    project_key: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[dict]:
    project = await _get_project(project_key, current_user, db)
    await _require_view_issues(project, current_user, db)
    issues, _total = await _sprint_service.backlog_issues(db, project.id, current_user)
    return [{"id": i.id, "subject": i.subject, "sprint_id": i.sprint_id} for i in issues]
