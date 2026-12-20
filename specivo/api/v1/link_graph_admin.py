"""Link graph administration: start a full rebuild, follow it, and read the graph's figures.

Per-project routes require ``manage_project`` (or a global admin); the
instance-wide ones require a global admin. A rebuild runs as a Celery task;
only one runs per scope (see ``link_graph_admin_service``), and a second
request while one runs is answered 409 with the running one's status.
"""

from __future__ import annotations

import uuid
from typing import Any

from celery.result import AsyncResult
from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin import require_global_admin
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError
from specivo.core.locks import FINISHED_TASK_STATES, LockUnavailableError, TokenLock, acquire_run_lock
from specivo.core.redis import get_redis
from specivo.core.security import get_current_user
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import agent_read_guard, agent_write_guard, maintenance_jobs
from specivo.services.link_graph_admin_service import (
    LINK_REBUILD_LOCK_TTL,
    for_viewer,
    job_for_viewer,
    last_result,
    project_stats,
    rebuild_lock_key,
)
from specivo.services.permission_service import Permission
from specivo.tasks import celery_app

router = APIRouter(tags=["link-graph-admin"])


async def _require_project_manage(project_key: str, user: User, db: AsyncSession) -> Project:
    # A project the caller cannot reach is "not found", like a missing key; an agent's person needs it too.
    return await agent_read_guard.managed_project(db, project_key, user, Permission.MANAGE_PROJECT)


async def _require_project_write(project_key: str, user: User, db: AsyncSession) -> Project:
    """:func:`_require_project_manage` for a change: an agent's person needs ``manage_project`` too."""
    return await agent_write_guard.managed_project(db, project_key, user, Permission.MANAGE_PROJECT)


async def _lock(project_id: int | None) -> TokenLock:
    return TokenLock(await get_redis(), rebuild_lock_key(project_id))


def _task_state(task_id: str) -> tuple[str, dict | None]:
    result = AsyncResult(task_id, app=celery_app)
    info = result.info
    return result.state, info if isinstance(info, dict) and result.state == "PROGRESS" else None


async def _status_payload(db: AsyncSession, project_id: int | None, user: User) -> dict[str, Any]:
    """The run in progress (from the Redis run lock and the task's meta) and the last result, as *user* may see them."""
    task_id: str | None = None
    lock_error = False
    try:
        task_id = await (await _lock(project_id)).holder()
    except LockUnavailableError:
        lock_error = True
    state, progress = ("IDLE", None)
    if task_id:
        state, progress = _task_state(task_id)
    return {
        "task_id": task_id,
        "state": state,
        "running": bool(task_id) and state not in FINISHED_TASK_STATES,
        "progress": progress,
        "lock_unavailable": lock_error,
        "last_result": for_viewer(await last_result(db, project_id), user),
        "job": job_for_viewer(
            await maintenance_jobs.describe(
                db, maintenance_jobs.JOB_LINK_REBUILD, maintenance_jobs.project_scope(project_id)
            ),
            user,
        ),
    }


async def _dispatch(
    db: AsyncSession,
    project_id: int | None,
    user: User,
    request: Request,
    *,
    restart: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Queue one rebuild of the scope under its run lock; record *user* as the requester and audit the request."""
    from specivo.tasks.entity_links import rebuild_link_graph_task

    task_id = str(uuid.uuid4())
    try:
        lock = await _lock(project_id)
        acquired = await acquire_run_lock(lock, task_id, LINK_REBUILD_LOCK_TTL, lambda holder: _task_state(holder)[0])
    except LockUnavailableError as exc:
        raise AppError(
            code="lock_unavailable",
            message="Cannot start a rebuild right now: the run lock is unavailable. Try again later.",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc
    if not acquired:
        raise AppError(
            code="link_rebuild_running",
            message="A link graph rebuild is already running.",
            status_code=status.HTTP_409_CONFLICT,
            details=await _status_payload(db, project_id, user),
        )
    try:
        rebuild_link_graph_task.apply_async(
            args=[project_id, user.login],
            kwargs={"restart": restart, "force": force, "requested_by_id": user.id},
            task_id=task_id,
        )
    except Exception as exc:
        await lock.release(task_id)
        raise AppError(
            code="queue_unavailable",
            message="Cannot start a rebuild right now: the task queue is unavailable.",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc
    await maintenance_jobs.audit_request(
        db,
        user,
        maintenance_jobs.RunAsked(
            maintenance_jobs.JOB_LINK_REBUILD,
            maintenance_jobs.project_scope(project_id),
            task_id,
            restart,
            force=force,
            project_id=project_id,
        ),
        request,
    )
    return {"task_id": task_id, "state": "PENDING", "running": True}


# ---------------------------------------------------------------------------
# Per project (manage_project)
# ---------------------------------------------------------------------------


_RESTART = Query(
    False,
    description="Start from the first source. By default a rebuild of the scope that did not finish "
    "resumes after its last committed batch.",
)
_FORCE = Query(
    False,
    description="Rebuild every source, also those whose text is unchanged since their links were built "
    "(skipped by default, unless a target may have changed: see the configuration guide).",
)


@router.post("/projects/{project_key}/links/rebuild/", status_code=status.HTTP_202_ACCEPTED)
async def rebuild_project_links(
    request: Request,
    project_key: str,
    restart: bool = _RESTART,
    force: bool = _FORCE,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> dict:
    """Start rebuilding every stored link of the project (issue descriptions, comments, wiki pages)."""
    project = await _require_project_write(project_key, current_user, db)
    return await _dispatch(db, project.id, current_user, request, restart=restart, force=force)


@router.get("/projects/{project_key}/links/rebuild/status/")
async def rebuild_project_links_status(
    project_key: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> dict:
    """Whether a rebuild runs (with ``progress``: processed / total sources), its last result, and the stats."""
    project = await _require_project_manage(project_key, current_user, db)
    payload = await _status_payload(db, project.id, current_user)
    payload["stats"] = await project_stats(db, current_user, project.id)
    return payload


@router.get("/projects/{project_key}/links/stats/")
async def project_link_stats(
    project_key: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> dict:
    """Stored links of the project by kind and source, structured links, unresolved targets, last rebuild."""
    project = await _require_project_manage(project_key, current_user, db)
    return await project_stats(db, current_user, project.id)


# ---------------------------------------------------------------------------
# Instance (global admin)
# ---------------------------------------------------------------------------


@router.post("/admin/links/rebuild/", status_code=status.HTTP_202_ACCEPTED)
async def rebuild_instance_links(
    request: Request,
    restart: bool = _RESTART,
    force: bool = _FORCE,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> dict:
    """Start rebuilding every stored link of the instance."""
    await require_global_admin(db, current_user, "Administrator access required")
    return await _dispatch(db, None, current_user, request, restart=restart, force=force)


@router.get("/admin/links/rebuild/status/")
async def rebuild_instance_links_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> dict:
    await require_global_admin(db, current_user, "Administrator access required")
    payload = await _status_payload(db, None, current_user)
    payload["stats"] = await project_stats(db, current_user, None)
    return payload
