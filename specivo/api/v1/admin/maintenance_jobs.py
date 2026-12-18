"""Admin API: progress of the corpus-wide maintenance jobs (backfills, FTS reindex, link rebuild).

Each job pages through its tables and commits batch by batch, recording where
it stands in ``maintenance_jobs`` (``specivo.services.maintenance_jobs``). This
lists those rows: rows done out of the total, when the run started and last
committed a batch, and whether it is running, done or failed (with the error).
A row still ``running`` whose ``last_batch_at`` is old belongs to a worker that
died; the next run of that job resumes from its cursor.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin import require_admin_api
from specivo.core.database import DB_SESSION
from specivo.models.user import User
from specivo.services import maintenance_jobs

router = APIRouter(tags=["admin"])


@router.get("/admin/maintenance-jobs/")
async def list_maintenance_jobs(
    job: str | None = Query(
        None, description="Only this job: embedding_backfill, fts_reindex, link_rebuild or audit_issue_ids."
    ),
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> list[dict[str, Any]]:
    """Every maintenance job run on record, most recently active first (admin only)."""
    return await maintenance_jobs.list_jobs(db, job)
