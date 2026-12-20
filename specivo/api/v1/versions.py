"""Versions API — CRUD and roadmap endpoints scoped to a project."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.core.security import get_current_user
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.version import RoadmapEntry, VersionCreate, VersionOut, VersionSort, VersionUpdate
from specivo.services import agent_write_guard
from specivo.services.api_key_scope import admin_reaches
from specivo.services.permission_service import Permission, check_permission
from specivo.services.project_service import ProjectService
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService
from specivo.services.version_service import VersionService

router = APIRouter(tags=["versions"])
_project_service = ProjectService()
_version_service = VersionService()
_audit = SecurityAuditService()

_SORT_HELP = (
    "Order as '<field>:<direction>': version (natural name, 0.2.0 < 0.10.0), due "
    "(due date, undated last) or status. Default 'due:asc': open and locked versions "
    "by due date, then closed versions."
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _get_project(project_key: str, user: User, db: AsyncSession) -> Project:
    """Resolve a project by key; raises NotFoundError if missing or inaccessible."""
    return await _project_service.get_readable_by_key(db, project_key.upper(), user)


async def _require_manage_versions(
    project: Project,
    user: User,
    db: AsyncSession,
) -> None:
    """Raise 403 if user lacks manage_versions on *project*, or its person does (an agent)."""
    if not await check_permission(user, project.id, Permission.MANAGE_VERSIONS, db):
        raise PermissionDeniedError("You do not have permission to manage versions")
    await agent_write_guard.project_setup_write(db, user, Permission.MANAGE_VERSIONS, project.id)


def _version_out(version, project_key: str) -> VersionOut:
    return VersionOut(
        id=version.id,
        name=version.name,
        description=version.description,
        status=version.status,
        effective_date=version.effective_date,
        sharing=version.sharing,
        wiki_page_title=version.wiki_page_title,
        project_key=project_key,
        created_at=version.created_at,
    )


async def _log_version(
    db: AsyncSession, request: Request, event: AuditEvent, user: User, project: Project, version_id: int, **details: Any
) -> None:
    """The audit row of a version write, as the MCP tools write it (sharing changes leave a trail)."""
    await _audit.log_event(
        session=db,
        event_type=event,
        user_id=user.id,
        project_id=project.id,
        resource_type="version",
        resource_id=version_id,
        details={"project_key": project.key, "version_id": version_id, **details},
        request=request,
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get(
    "/projects/{project_key}/versions/",
    response_model=list[VersionOut],
)
async def list_versions(
    project_key: str,
    sort: VersionSort | None = Query(default=None, description=_SORT_HELP),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[VersionOut]:
    project = await _get_project(project_key, current_user, db)
    versions = await _version_service.list_for_project(db, project.id, sort)
    return [_version_out(v, project.key) for v in versions]


@router.post(
    "/projects/{project_key}/versions/",
    response_model=VersionOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_version(
    project_key: str,
    data: VersionCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> VersionOut:
    project = await _get_project(project_key, current_user, db)
    await _require_manage_versions(project, current_user, db)
    version = await _version_service.create(db, project, data, actor=current_user)
    await _log_version(
        db,
        request,
        AuditEvent.VERSION_CREATED,
        current_user,
        project,
        version.id,
        name=version.name,
        sharing=version.sharing,
    )
    return _version_out(version, project.key)


@router.get(
    "/projects/{project_key}/versions/search/",
)
async def search_versions(
    project_key: str,
    q: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    include_shared: bool = Query(
        default=False,
        description=(
            "Also offer the versions other projects share with this one (that the caller may see), "
            "each with its project_key, and page with offset/limit for any q."
        ),
    ),
    offset: int = Query(default=0, ge=0, description="With include_shared: matches to skip."),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[dict]:
    """Autocomplete search for versions.

    Empty/missing ``q`` returns the first 10 versions in picker order. Non-empty
    ``q`` performs a case-insensitive substring match on name, capped at
    ``limit``. With ``include_shared`` the shared versions visible in the
    project are included and every query is paged by ``offset``/``limit`` (a
    page shorter than ``limit`` is the last). Picker order is by version
    number, not due date: open and locked versions first, ascending (the next
    release leads), then closed versions, newest version first.
    Requires ``view_issues`` on the project.
    """
    project = await _get_project(project_key, current_user, db)
    if not admin_reaches(current_user, project.id):
        allowed = await check_permission(current_user, project.id, Permission.VIEW_ISSUES, db)
        if not allowed:
            raise PermissionDeniedError("You do not have permission to view issues")
    if include_shared:
        pairs = await _version_service.search_visible(db, project, current_user, q, offset=offset, limit=limit)
    else:
        pairs = [(v, project.key) for v in await _version_service.search_for_project(db, project.id, q, limit=limit)]
    results: list[dict] = []
    for v, owner_key in pairs:
        ed = v.effective_date
        row = {
            "id": v.id,
            "name": v.name,
            "status": v.status,
            # Version.effective_date is typed as Mapped[object] in the model;
            # narrow to date via duck-typing before calling isoformat().
            "effective_date": ed.isoformat() if ed and hasattr(ed, "isoformat") else None,
        }
        if include_shared:
            row["project_key"] = owner_key
        results.append(row)
    return results


@router.get(
    "/projects/{project_key}/versions/{version_id}/",
    response_model=VersionOut,
)
async def get_version(
    project_key: str,
    version_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> VersionOut:
    project = await _get_project(project_key, current_user, db)
    version = await _version_service.get_by_id(db, version_id)
    if version.project_id != project.id:
        raise NotFoundError(f"Version {version_id} not found in project '{project.key}'")
    return _version_out(version, project.key)


@router.patch(
    "/projects/{project_key}/versions/{version_id}/",
    response_model=VersionOut,
)
async def update_version(
    project_key: str,
    version_id: int,
    data: VersionUpdate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> VersionOut:
    project = await _get_project(project_key, current_user, db)
    await _require_manage_versions(project, current_user, db)
    version = await _version_service.get_by_id(db, version_id)
    if version.project_id != project.id:
        raise NotFoundError(f"Version {version_id} not found in project '{project.key}'")
    before = version.sharing
    version = await _version_service.update(db, version, data, actor=current_user)
    changed = sorted(data.model_dump(exclude_unset=True))
    sharing = {"sharing_from": before, "sharing_to": version.sharing} if version.sharing != before else {}
    await _log_version(
        db, request, AuditEvent.VERSION_UPDATED, current_user, project, version.id, fields=changed, **sharing
    )
    return _version_out(version, project.key)


@router.delete(
    "/projects/{project_key}/versions/{version_id}/",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_version(
    project_key: str,
    version_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> None:
    """Delete a version; its issues lose it (counted in the audit row). 409 while other projects' issues use it."""
    project = await _get_project(project_key, current_user, db)
    await _require_manage_versions(project, current_user, db)
    version = await _version_service.get_by_id(db, version_id)
    if version.project_id != project.id:
        raise NotFoundError(f"Version {version_id} not found in project '{project.key}'")
    name, sharing = version.name, version.sharing
    cleared = await _version_service.delete(db, version)
    await _log_version(
        db,
        request,
        AuditEvent.VERSION_DELETED,
        current_user,
        project,
        version_id,
        name=name,
        sharing=sharing,
        **cleared,
    )


@router.get(
    "/projects/{project_key}/roadmap/",
    response_model=list[RoadmapEntry],
)
async def get_roadmap(
    project_key: str,
    sort: VersionSort | None = Query(default=None, description=_SORT_HELP),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[RoadmapEntry]:
    project = await _get_project(project_key, current_user, db)
    return await _version_service.roadmap(db, project, current_user, sort)
