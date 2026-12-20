"""Search FTS admin API — instance default + per-project language and reindex.

Instance-level routes require global admin; per-project routes require
``manage_project``. Reindex runs as a background Celery task; status is polled.
Only one reindex runs per scope, and an instance reindex never alongside a
project one: a second request gets 409, and an instance request made while
projects are being reindexed waits for them (see ``_take_run_lock`` and
``specivo.tasks.search``).
"""

from __future__ import annotations

import json
import uuid

from celery.result import AsyncResult
from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin import require_global_admin
from specivo.core.config import _ALLOWED_FTS_LANGUAGES
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, ValidationError
from specivo.core.locks import (
    FINISHED_TASK_STATES,
    LockUnavailableError,
    TokenLock,
    acquire_run_lock,
    clear_if_finished,
)
from specivo.core.redis import get_redis
from specivo.core.security import get_current_user
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import agent_read_guard, agent_write_guard, maintenance_jobs
from specivo.services.permission_service import Permission
from specivo.services.settings_service import SettingsService
from specivo.tasks import celery_app
from specivo.tasks.search import (
    FTS_INSTANCE_PENDING_KEY,
    FTS_PROJECT_LOCK_PATTERN,
    FTS_REINDEX_LOCK_TTL,
    fts_lock_key,
    last_result_key,
    reindex_fts_task,
    reindex_needed_key,
    running_task_key,
)

router = APIRouter(tags=["search-admin"])
_settings = SettingsService()

_INSTANCE_DEFAULT_KEY = "search_fts_language"
_RUNNING_STATES = {"STARTED", "PROGRESS", "RETRY", "WAITING"}


class InstanceLanguageIn(BaseModel):
    language: str


class ProjectLanguageIn(BaseModel):
    language: str | None = None  # None / "" / "inherit" => inherit instance default


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _require_project_manage(project_key: str, user: User, db: AsyncSession) -> Project:
    # A project the caller cannot reach is "not found", like a missing key; an agent's person needs it too.
    return await agent_read_guard.managed_project(db, project_key, user, Permission.MANAGE_PROJECT)


async def _require_project_write(project_key: str, user: User, db: AsyncSession) -> Project:
    """:func:`_require_project_manage` for a change: an agent's person needs ``manage_project`` too."""
    return await agent_write_guard.managed_project(db, project_key, user, Permission.MANAGE_PROJECT)


def _validate_language(value: str) -> str:
    if value not in _ALLOWED_FTS_LANGUAGES:
        raise ValidationError(
            message=f"Invalid FTS language {value!r}. Must be one of: {', '.join(sorted(_ALLOWED_FTS_LANGUAGES))}"
        )
    return value


async def _last_result(db: AsyncSession, project_id: int | None) -> dict | None:
    raw = await _settings.get(db, last_result_key(project_id))
    if not raw:
        return None
    try:
        result: dict = json.loads(raw)
    except json.JSONDecodeError, TypeError:
        return None
    return result


async def _running(db: AsyncSession, project_id: int | None) -> tuple[bool, str | None]:
    task_id = await _settings.get(db, running_task_key(project_id))
    if not task_id:
        return False, None
    state = AsyncResult(task_id, app=celery_app).state
    return state in _RUNNING_STATES, task_id


async def _reindex_needed(db: AsyncSession, project_id: int | None) -> bool:
    return (await _settings.get(db, reindex_needed_key(project_id))) == "1"


def _task_state(task_id: str) -> str:
    return str(AsyncResult(task_id, app=celery_app).state)


async def _project_runs_active(redis: Redis) -> bool:
    """Whether any project reindex holds its run lock with a task that has not finished."""
    async for key in redis.scan_iter(match=FTS_PROJECT_LOCK_PATTERN):
        holder = await TokenLock(redis, key.decode() if isinstance(key, bytes) else key).holder()
        if holder and _task_state(holder) not in FINISHED_TASK_STATES:
            return True
    return False


def _already_running() -> AppError:
    return AppError(
        code="reindex_running",
        message="A reindex is already running for this scope",
        status_code=status.HTTP_409_CONFLICT,
    )


def _instance_pending() -> AppError:
    return AppError(
        code="reindex_running",
        message="An instance-wide reindex is running or waiting to start; try again when it has finished",
        status_code=status.HTTP_409_CONFLICT,
    )


async def _take_run_lock(redis: Redis, project_id: int | None, task_id: str) -> str:
    """Take the scope's run lock for *task_id*; return the state to report, or raise 409.

    A project run takes its lock in one atomic step that fails while the
    instance lock or the instance-pending marker exists, so no project run
    can start once an instance run has been asked for. An instance run is
    never refused because projects are being reindexed (a project manager
    must not be able to keep it out by starting project runs): it takes the
    instance lock, and when project runs are active it also sets the pending
    marker and reports ``PENDING_INSTANCE``; its task then waits for them to
    finish (see ``specivo.tasks.search``).
    """
    lock = TokenLock(redis, fts_lock_key(project_id))
    marker = TokenLock(redis, FTS_INSTANCE_PENDING_KEY)
    if project_id is not None:
        instance = TokenLock(redis, fts_lock_key(None))
        for stale in (instance, marker, lock):
            await clear_if_finished(stale, _task_state)
        outcome = await lock.acquire_unless(task_id, FTS_REINDEX_LOCK_TTL, [instance.key, marker.key])
        if outcome < 0:
            raise _instance_pending()
        if outcome == 0:
            raise _already_running()
        return "PENDING"
    if not await acquire_run_lock(lock, task_id, FTS_REINDEX_LOCK_TTL, _task_state):
        raise _already_running()
    if not await _project_runs_active(redis):
        return "PENDING"
    await clear_if_finished(marker, _task_state)
    # Lives as long as the run lock; the waiting task extends both on every check.
    await marker.acquire(task_id, FTS_REINDEX_LOCK_TTL)
    return "PENDING_INSTANCE"


async def _dispatch_reindex(
    db: AsyncSession, project_id: int | None, user: User, request: Request, restart: bool = False
) -> dict:
    """Queue one reindex of the scope (see ``_take_run_lock``); 409 when refused, 503 without Redis.

    The run lock is taken atomically (``SET NX EX`` holding the new task id)
    before anything is queued, so two requests at once queue one task. The
    job row records *user* as the requester, and the request is audited
    (``maintenance_run_requested``).
    """
    task_id = str(uuid.uuid4())
    try:
        redis = await get_redis()
        state = await _take_run_lock(redis, project_id, task_id)
    except (LockUnavailableError, RedisError) as exc:
        raise AppError(
            code="lock_unavailable",
            message="Cannot start a reindex right now: the run lock is unavailable. Try again later.",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc
    try:
        reindex_fts_task.apply_async(
            args=[project_id], kwargs={"restart": restart, "requested_by_id": user.id}, task_id=task_id
        )
    except Exception as exc:
        await TokenLock(redis, fts_lock_key(project_id)).release(task_id)
        await TokenLock(redis, FTS_INSTANCE_PENDING_KEY).release(task_id)
        raise AppError(
            code="queue_unavailable",
            message="Cannot start a reindex right now: the task queue is unavailable.",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        ) from exc
    await _settings.set_many(db, {running_task_key(project_id): task_id})
    await maintenance_jobs.audit_request(
        db,
        user,
        maintenance_jobs.RunAsked(
            maintenance_jobs.JOB_FTS_REINDEX,
            maintenance_jobs.project_scope(project_id),
            task_id,
            restart,
            project_id=project_id,
        ),
        request,
    )
    await db.commit()
    return {"task_id": task_id, "state": state}


async def _status_payload(db: AsyncSession, project_id: int | None, user: User) -> dict:
    running, task_id = await _running(db, project_id)
    meta: dict | None = None
    state = "IDLE"
    if task_id:
        ar = AsyncResult(task_id, app=celery_app)
        state = ar.state
        info = ar.info
        if isinstance(info, dict):
            meta = info
    return {
        "task_id": task_id,
        "state": state,
        "running": running,
        "progress": meta,
        "last_result": await _last_result(db, project_id),
        "reindex_needed": await _reindex_needed(db, project_id),
        "job": maintenance_jobs.for_viewer(
            await maintenance_jobs.describe(
                db, maintenance_jobs.JOB_FTS_REINDEX, maintenance_jobs.project_scope(project_id)
            ),
            user,
        ),
    }


# ---------------------------------------------------------------------------
# Instance-level (global admin)
# ---------------------------------------------------------------------------


@router.get("/admin/search/fts/")
async def get_instance_fts(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> dict:
    await require_global_admin(db, current_user, "Administrator access required")
    language = await _settings.get(db, _INSTANCE_DEFAULT_KEY, "english")
    return {
        "language": language,
        "allowed": sorted(_ALLOWED_FTS_LANGUAGES),
        **await _status_payload(db, None, current_user),
    }


@router.put("/admin/search/fts/language/")
async def set_instance_fts(
    data: InstanceLanguageIn,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> dict:
    await require_global_admin(db, current_user, "Administrator access required")
    lang = _validate_language(data.language)
    await _settings.set_many(db, {_INSTANCE_DEFAULT_KEY: lang, reindex_needed_key(None): "1"})
    await db.commit()
    return await get_instance_fts(current_user, db)


_RESTART = Query(
    False,
    description="Start from the first row. By default a reindex of the scope that did not finish resumes "
    "after its last committed batch (unless a search language changed since it began).",
)


@router.post("/admin/search/reindex/", status_code=status.HTTP_202_ACCEPTED)
async def reindex_instance(
    request: Request,
    restart: bool = _RESTART,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> dict:
    await require_global_admin(db, current_user, "Administrator access required")
    return await _dispatch_reindex(db, None, current_user, request, restart)


@router.get("/admin/search/reindex/status/")
async def reindex_instance_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> dict:
    await require_global_admin(db, current_user, "Administrator access required")
    return await _status_payload(db, None, current_user)


# ---------------------------------------------------------------------------
# Per-project (manage_project)  # noqa: ERA001
# ---------------------------------------------------------------------------


@router.get("/projects/{project_key}/search/fts/")
async def get_project_fts(
    project_key: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> dict:
    project = await _require_project_manage(project_key, current_user, db)
    instance_default = await _settings.get(db, _INSTANCE_DEFAULT_KEY, "english")
    return {
        "language": project.fts_language,  # None = inherit
        "effective": project.fts_language or instance_default,
        "instance_default": instance_default,
        "allowed": sorted(_ALLOWED_FTS_LANGUAGES),
        **await _status_payload(db, project.id, current_user),
    }


@router.put("/projects/{project_key}/search/fts/language/")
async def set_project_fts(
    project_key: str,
    data: ProjectLanguageIn,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> dict:
    project = await _require_project_write(project_key, current_user, db)
    value = (data.language or "").strip().lower()
    project.fts_language = None if value in ("", "inherit") else _validate_language(value)
    db.add(project)
    await _settings.set_many(db, {reindex_needed_key(project.id): "1"})
    await db.commit()
    return await get_project_fts(project_key, current_user, db)


@router.post("/projects/{project_key}/search/reindex/", status_code=status.HTTP_202_ACCEPTED)
async def reindex_project(
    request: Request,
    project_key: str,
    restart: bool = _RESTART,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> dict:
    project = await _require_project_write(project_key, current_user, db)
    return await _dispatch_reindex(db, project.id, current_user, request, restart)


@router.get("/projects/{project_key}/search/reindex/status/")
async def reindex_project_status(
    project_key: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> dict:
    project = await _require_project_manage(project_key, current_user, db)
    return await _status_payload(db, project.id, current_user)
