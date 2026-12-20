"""Metadata schema discovery API — agents and users discover available fields."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.schemas.metadata_schema import MetadataSchemaOut
from specivo.services.metadata_schema_service import MetadataSchemaService
from specivo.services.project_service import ProjectService

router = APIRouter(tags=["metadata"])
_schema_service = MetadataSchemaService()
_project_service = ProjectService()


@router.get(
    "/projects/{project_key}/metadata-schemas/",
    response_model=list[MetadataSchemaOut],
    summary="Discover metadata schemas for a project",
)
async def discover_schemas(
    project_key: str,
    tracker_id: int | None = Query(None, description="Filter by tracker"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[MetadataSchemaOut]:
    """Return metadata schemas applicable to a project.

    When ``tracker_id`` is provided, returns both project-wide schemas
    (tracker_id=NULL) and tracker-specific schemas. Agents use this to
    discover what metadata fields are available before creating issues.
    Needs ``view_issues`` (403 without it), as the MCP tool does.
    """
    project = await _project_service.get_readable_by_key(db, project_key.upper(), current_user)
    schemas = await _schema_service.discover(db, current_user, project.id, tracker_id=tracker_id)
    return [MetadataSchemaOut.model_validate(s) for s in schemas]
