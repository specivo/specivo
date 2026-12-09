"""Recurring patterns API — project-scoped CRUD, occurrence preview, and edit-scope.

A recurring pattern is a project-owned template that spawns issues on a schedule.
These endpoints mirror the Versions router: project-scoped paths, the shared
``_get_project`` / ``require_project_access`` helpers, and a
``_require_manage_recurring_tasks`` permission gate for mutating operations.

Read operations (list, detail, occurrences preview) require ``view_issues``;
mutating operations (create, update, delete, skip, override, split, take over)
require ``manage_recurring_tasks``. Every path that names a pattern sees only
the patterns the caller may see (``pattern_visibility``): a private pattern is
seen like its private issues, and a hidden one answers the same 404 as an
unknown id.
"""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import PermissionDeniedError
from specivo.core.security import get_current_user
from specivo.core.utils import utcnow
from specivo.models.project import Project
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.user import User
from specivo.schemas.recurring_pattern import (
    OccurrencePreview,
    OverrideOccurrenceRequest,
    RecurrenceExceptionOut,
    RecurringPatternCreate,
    RecurringPatternOut,
    RecurringPatternUpdate,
    SkipOccurrenceRequest,
    SkippedOccurrenceOut,
    SplitFromRequest,
    TakeOverRequest,
)
from specivo.services.api_key_scope import admin_reaches
from specivo.services.permission_service import Permission, check_permission
from specivo.services.project_service import ProjectService
from specivo.services.recurring_pattern_service import RecurringPatternService
from specivo.services.recurring_skip_reasons import may_see_skip_detail, skip_views

router = APIRouter(tags=["recurring-patterns"])
_project_service = ProjectService()
_pattern_service = RecurringPatternService()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _get_project(project_key: str, user: User, db: AsyncSession) -> Project:
    """Resolve a project by key; raises NotFoundError if missing or inaccessible."""
    project = await _project_service.get_by_key(db, project_key.upper())
    await _project_service.require_project_access(db, project, user)
    return project


async def _require_view_issues(project: Project, user: User, db: AsyncSession) -> None:
    """Raise 403 if user lacks view_issues on *project*."""
    if admin_reaches(user, project.id):
        return
    allowed = await check_permission(user, project.id, Permission.VIEW_ISSUES, db)
    if not allowed:
        raise PermissionDeniedError("You do not have permission to view issues")


async def _require_manage_recurring_tasks(
    project: Project,
    user: User,
    db: AsyncSession,
) -> None:
    """Raise 403 if user lacks manage_recurring_tasks on *project*."""
    if admin_reaches(user, project.id):
        return
    allowed = await check_permission(user, project.id, Permission.MANAGE_RECURRING_TASKS, db)
    if not allowed:
        raise PermissionDeniedError("You do not have permission to manage recurring tasks")


async def _get_pattern_in_project(pattern_id: int, project: Project, user: User, db: AsyncSession) -> RecurringPattern:
    """Load a pattern of *project* that *user* may see; 404 for an unknown, foreign or hidden one alike."""
    return await _pattern_service.get_visible(db, project, pattern_id, user)


async def _get_pattern_for_write(pattern_id: int, project: Project, user: User, db: AsyncSession) -> RecurringPattern:
    """:func:`_get_pattern_in_project` for a write: the "on behalf of" guard first (``get_for_write``)."""
    return await _pattern_service.get_for_write(db, project, pattern_id, user)


def _pattern_out(pattern: RecurringPattern, project_key: str, latest_seen: bool) -> RecurringPatternOut:
    # project_key is derived (not an ORM column). Stash it on the instance so
    # the ``from_attributes`` validator can read it like any other field; the
    # attribute is transient and never persisted.
    pattern.project_key = project_key  # type: ignore[attr-defined]
    out = RecurringPatternOut.model_validate(pattern)
    if not latest_seen:
        # The latest generated issue is hidden from the caller: as if nothing was generated yet.
        out = out.model_copy(update={"last_generated_occurrence_at": None})
    return out


async def _patterns_out(
    db: AsyncSession, user: User, project: Project, patterns: list[RecurringPattern]
) -> list[RecurringPatternOut]:
    """*patterns* as *user* sees them: ``last_generated_occurrence_at`` only when they see that issue."""
    seen = await _pattern_service.latest_generated_seen(db, user, project, patterns)
    return [_pattern_out(pattern, project.key, pattern.id in seen) for pattern in patterns]


async def _one_pattern_out(
    db: AsyncSession, user: User, project: Project, pattern: RecurringPattern
) -> RecurringPatternOut:
    return (await _patterns_out(db, user, project, [pattern]))[0]


# ---------------------------------------------------------------------------
# CRUD endpoints
# ---------------------------------------------------------------------------


@router.get(
    "/projects/{project_key}/recurring-patterns/",
    response_model=list[RecurringPatternOut],
)
async def list_recurring_patterns(
    project_key: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> list[RecurringPatternOut]:
    project = await _get_project(project_key, current_user, db)
    await _require_view_issues(project, current_user, db)
    patterns = await _pattern_service.list_for_project(db, project, current_user)
    return await _patterns_out(db, current_user, project, patterns)


@router.post(
    "/projects/{project_key}/recurring-patterns/",
    response_model=RecurringPatternOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_recurring_pattern(
    project_key: str,
    data: RecurringPatternCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RecurringPatternOut:
    project = await _get_project(project_key, current_user, db)
    await _require_manage_recurring_tasks(project, current_user, db)
    pattern = await _pattern_service.create(db, project, data, current_user)
    return await _one_pattern_out(db, current_user, project, pattern)


@router.get(
    "/projects/{project_key}/recurring-patterns/{pattern_id}/",
    response_model=RecurringPatternOut,
)
async def get_recurring_pattern(
    project_key: str,
    pattern_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RecurringPatternOut:
    project = await _get_project(project_key, current_user, db)
    await _require_view_issues(project, current_user, db)
    pattern = await _get_pattern_in_project(pattern_id, project, current_user, db)
    return await _one_pattern_out(db, current_user, project, pattern)


@router.patch(
    "/projects/{project_key}/recurring-patterns/{pattern_id}/",
    response_model=RecurringPatternOut,
)
async def update_recurring_pattern(
    project_key: str,
    pattern_id: int,
    data: RecurringPatternUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RecurringPatternOut:
    project = await _get_project(project_key, current_user, db)
    await _require_manage_recurring_tasks(project, current_user, db)
    pattern = await _get_pattern_for_write(pattern_id, project, current_user, db)
    pattern = await _pattern_service.update(db, pattern, data, current_user)
    # ``updated_at`` is refreshed server-side (onupdate=now()); reload so the
    # response serialiser does not trigger lazy IO in the async sync boundary.
    await db.refresh(pattern)
    return await _one_pattern_out(db, current_user, project, pattern)


@router.delete(
    "/projects/{project_key}/recurring-patterns/{pattern_id}/",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_recurring_pattern(
    project_key: str,
    pattern_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> None:
    project = await _get_project(project_key, current_user, db)
    await _require_manage_recurring_tasks(project, current_user, db)
    pattern = await _get_pattern_for_write(pattern_id, project, current_user, db)
    await _pattern_service.delete(db, pattern, current_user)


# ---------------------------------------------------------------------------
# Occurrence preview (DB-free, via the engine)
# ---------------------------------------------------------------------------


@router.get(
    "/projects/{project_key}/recurring-patterns/{pattern_id}/occurrences/",
    response_model=OccurrencePreview,
)
async def preview_occurrences(
    project_key: str,
    pattern_id: int,
    days: int | None = Query(
        default=None,
        ge=1,
        description=(
            "Look-ahead window in days from now. Defaults to the pattern's "
            "creation_lead_time_days; capped at the server's configured "
            "recurring_tasks_max_lead_time_days."
        ),
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> OccurrencePreview:
    """Preview upcoming occurrences without materialising any issues.

    The window runs from ``now`` to ``now + days`` (UTC). ``days`` defaults to
    the pattern's ``creation_lead_time_days`` and is capped at the server's
    ``recurring_tasks_max_lead_time_days`` so a request can never expand an
    unbounded series. The pattern's skip exceptions are loaded and passed as
    EXDATEs, so the preview matches what generation would actually produce.
    ``skipped`` lists the pattern's newest skips with why each was skipped; the
    refusal behind a generator skip only for a caller who may manage recurring
    tasks (else ``reason`` is ``generator``).
    """
    project = await _get_project(project_key, current_user, db)
    await _require_view_issues(project, current_user, db)
    pattern = await _get_pattern_in_project(pattern_id, project, current_user, db)

    window_days = _pattern_service.preview_window_days(pattern, days)
    now = utcnow()
    occurrences = await _pattern_service.upcoming_occurrences(db, pattern, now, now + timedelta(days=window_days))
    detailed = await may_see_skip_detail(db, current_user, project.id)
    skipped = skip_views(await _pattern_service.skipped_occurrences(db, pattern), detailed=detailed)
    return OccurrencePreview(
        occurrences=occurrences,
        count=len(occurrences),
        skipped=[SkippedOccurrenceOut.model_validate(skip) for skip in skipped],
    )


# ---------------------------------------------------------------------------
# Edit-scope endpoints
# ---------------------------------------------------------------------------


@router.post(
    "/projects/{project_key}/recurring-patterns/{pattern_id}/skip/",
    response_model=RecurrenceExceptionOut,
)
async def skip_occurrence(
    project_key: str,
    pattern_id: int,
    body: SkipOccurrenceRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RecurrenceExceptionOut:
    project = await _get_project(project_key, current_user, db)
    await _require_manage_recurring_tasks(project, current_user, db)
    pattern = await _get_pattern_for_write(pattern_id, project, current_user, db)
    change = await _pattern_service.skip_occurrence(db, pattern, body.occurrence_at, current_user)
    return RecurrenceExceptionOut.of(change.exception, change.issue_id)


@router.post(
    "/projects/{project_key}/recurring-patterns/{pattern_id}/override/",
    response_model=RecurrenceExceptionOut,
)
async def override_occurrence(
    project_key: str,
    pattern_id: int,
    body: OverrideOccurrenceRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RecurrenceExceptionOut:
    project = await _get_project(project_key, current_user, db)
    await _require_manage_recurring_tasks(project, current_user, db)
    pattern = await _get_pattern_for_write(pattern_id, project, current_user, db)
    change = await _pattern_service.override_occurrence(db, pattern, body.occurrence_at, body.payload, current_user)
    return RecurrenceExceptionOut.of(change.exception, change.issue_id)


@router.post(
    "/projects/{project_key}/recurring-patterns/{pattern_id}/split/",
    response_model=RecurringPatternOut,
    status_code=status.HTTP_201_CREATED,
)
async def split_recurring_pattern(
    project_key: str,
    pattern_id: int,
    body: SplitFromRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RecurringPatternOut:
    """Split a series this-and-future: terminate the old one, create a new one.

    Returns the newly created (future) pattern.
    """
    project = await _get_project(project_key, current_user, db)
    await _require_manage_recurring_tasks(project, current_user, db)
    pattern = await _get_pattern_for_write(pattern_id, project, current_user, db)
    new_pattern = await _pattern_service.split_from(db, pattern, body.occurrence_at, body.new_pattern, current_user)
    # Reload so server-defaulted timestamps are populated before serialising.
    await db.refresh(new_pattern)
    return await _one_pattern_out(db, current_user, project, new_pattern)


@router.post(
    "/projects/{project_key}/recurring-patterns/{pattern_id}/take-over/",
    response_model=RecurringPatternOut,
)
async def take_over_recurring_pattern(
    project_key: str,
    pattern_id: int,
    body: TakeOverRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> RecurringPatternOut:
    """Make the caller the pattern's author, so its later issues are written as them.

    For a series whose author left or lost access. Needs
    ``manage_recurring_tasks``, plus ``add_issues`` (and ``set_issues_private``
    for a pattern whose privacy differs from its tracker's default) for the
    caller, and for the person an agent works for. 409 on a stale
    ``lock_version``.
    """
    project = await _get_project(project_key, current_user, db)
    await _require_manage_recurring_tasks(project, current_user, db)
    pattern = await _get_pattern_for_write(pattern_id, project, current_user, db)
    pattern = await _pattern_service.take_over(db, pattern, current_user, lock_version=body.lock_version)
    await db.refresh(pattern)
    return await _one_pattern_out(db, current_user, project, pattern)
