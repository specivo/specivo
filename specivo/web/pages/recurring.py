"""Web recurring-pattern pages: management list and pattern detail.

These mirror the sprint/version web pages: the signed-in user and the project
come from the shared ``WebUser`` / ``ProjectForReader`` dependencies, and
permissions are gated through ``check_permission``. Viewing requires ``view_issues``;
managing (create / edit / skip / delete / take over) requires ``manage_recurring_tasks``.
Only the patterns the reader may see are listed or opened (``pattern_visibility``).

Server rendering provides the no-JS / SEO-friendly initial view (the pattern
list, the schedule summary, and already-generated instances). Alpine.js + the
REST API drive all mutation (create / edit / enable-toggle / delete / skip) and
the live "next occurrences" preview — exactly as the settings versions tab does.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import available_timezones

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.services.issue_assignees import assignee_choices
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import Permission, check_permission
from specivo.services.project_service import ProjectService
from specivo.services.recurring_occurrences import SKIPPED_LIST_LIMIT
from specivo.services.recurring_pattern_service import RecurringPatternService
from specivo.services.recurring_skip_reasons import (
    may_see_skip_detail,
    skip_reason_label,
    skip_views,
    take_over_suggested,
)
from specivo.services.recurring_take_over import writer_names
from specivo.services.settings_service import SettingsService
from specivo.web.deps import ProjectForReader, WebUser, get_templates

if TYPE_CHECKING:
    from specivo.models.project import Project
    from specivo.models.recurring_pattern import RecurringPattern
    from specivo.models.user import User

router = APIRouter(tags=["web-recurring"], include_in_schema=False)

_project_svc = ProjectService()
_pattern_svc = RecurringPatternService()
_issue_svc = IssueService()
_settings_svc = SettingsService()


async def _default_timezone(user: User, db: AsyncSession) -> str:
    """Resolve the timezone a new pattern should default to.

    Priority: the user's own profile timezone (if they customised it away from
    the UTC default), then the instance-wide ``default_timezone`` setting, then
    UTC. The browser timezone is deliberately NOT used.
    """
    user_tz = user.timezone if user.timezone and user.timezone != "UTC" else None
    if user_tz:
        return user_tz
    instance_tz = (await _settings_svc.get_all(db)).get("default_timezone")
    return instance_tz or "UTC"


# Number of upcoming occurrences shown in the server-rendered schedule summary.
_PREVIEW_COUNT = 5

# Full IANA timezone list, passed into the create/edit form's searchable
# timezone combobox so it filters client-side (no JS round-trip, CSP-safe).
# Sorted once at import time — the call walks the tz database on disk.
_TIMEZONE_OPTIONS = sorted(available_timezones())


async def _can_manage(user: User, project: Project, db: AsyncSession) -> bool:
    """True if the user may manage recurring tasks in this project."""
    return user.is_admin or await check_permission(user, project.id, Permission.MANAGE_RECURRING_TASKS, db)


async def _can_view(user: User, project: Project, db: AsyncSession) -> bool:
    """True if the user may view issues (and thus recurring patterns)."""
    return user.is_admin or await check_permission(user, project.id, Permission.VIEW_ISSUES, db)


async def _visible_pattern(db: AsyncSession, project: Project, pattern_id: int, user: User) -> RecurringPattern:
    """The pattern of *project* that *user* may see; 404 alike for an unknown, foreign or hidden one."""
    try:
        return await _pattern_svc.get_visible(db, project, pattern_id, user)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Recurring pattern not found") from None


async def _lookups_context(db: AsyncSession) -> dict[str, list[dict]]:
    """Load trackers / statuses / priorities for the create-edit form selects."""
    trackers = (await db.execute(select(Tracker).order_by(Tracker.position))).scalars().all()
    statuses = (await db.execute(select(IssueStatus).order_by(IssueStatus.position))).scalars().all()
    priorities = (await db.execute(select(IssuePriority).order_by(IssuePriority.position))).scalars().all()
    return {
        "trackers_data": [{"id": t.id, "name": t.name} for t in trackers],
        "statuses_data": [{"id": s.id, "name": s.name} for s in statuses],
        "priorities_data": [{"id": p.id, "name": p.name} for p in priorities],
    }


def _pattern_summary(pattern: RecurringPattern) -> dict[str, Any]:
    """Build a JSON-serialisable summary of a pattern for Alpine initial state."""
    return {
        "id": pattern.id,
        "name": pattern.name,
        "enabled": pattern.enabled,
        "freq": pattern.freq,
        "rrule_interval": pattern.rrule_interval,
        "byday": pattern.byday,
        "bymonthday": pattern.bymonthday,
        "bysetpos": pattern.bysetpos,
        "anchor_mode": pattern.anchor_mode,
        "base_date_strategy": pattern.base_date_strategy,
        "timezone": pattern.timezone,
        "creation_lead_time_days": pattern.creation_lead_time_days,
        "template_tracker_id": pattern.template_tracker_id,
        "template_status_id": pattern.template_status_id,
        "template_priority_id": pattern.template_priority_id,
        "template_assigned_to_id": pattern.template_assigned_to_id,
        "template_subject": pattern.template_subject,
        "template_description": pattern.template_description or "",
        "carry_over": pattern.carry_over or {},
        "reset_checklist": pattern.reset_checklist,
        "assignee_rotation": pattern.assignee_rotation,
        "dtstart": pattern.dtstart.isoformat() if pattern.dtstart else None,
        "lock_version": pattern.lock_version,
    }


@router.get(
    "/projects/{project_key}/recurring-patterns/",
    response_class=HTMLResponse,
)
async def recurring_list(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the recurring-patterns management list for a project."""

    if not await _can_view(user, project, db):
        raise HTTPException(status_code=403, detail="Permission denied")

    patterns = await _pattern_svc.list_for_project(db, project, user)
    can_manage = await _can_manage(user, project, db)
    members = await _project_svc.list_members(db, project)
    lookups = await _lookups_context(db)

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/projects/recurring_list.html",
        context={
            "user": user,
            "active_page": "recurring",
            "active_project": project,
            "project": project,
            "patterns": patterns,
            "patterns_json": [_pattern_summary(p) for p in patterns],
            "can_manage_recurring": can_manage,
            "members": members,
            **lookups,
        },
    )


@router.get(
    "/projects/{project_key}/recurring-patterns/new/",
    response_class=HTMLResponse,
)
async def recurring_create_form(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the dedicated create-pattern form page."""

    if not await _can_manage(user, project, db):
        raise HTTPException(status_code=403, detail="Permission denied")

    members = assignee_choices(await _project_svc.list_members(db, project))
    lookups = await _lookups_context(db)

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/projects/recurring_pattern_form.html",
        context={
            "user": user,
            "active_page": "recurring",
            "active_project": project,
            "project": project,
            "mode": "create",
            "pattern": None,
            "pattern_json": None,
            "members": members,
            "timezone_options": _TIMEZONE_OPTIONS,
            "default_timezone": await _default_timezone(user, db),
            **lookups,
        },
    )


@router.get(
    "/projects/{project_key}/recurring-patterns/{pattern_id}/edit/",
    response_class=HTMLResponse,
)
async def recurring_edit_form(
    pattern_id: int,
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the dedicated edit-pattern form page (carries lock_version)."""

    if not await _can_manage(user, project, db):
        raise HTTPException(status_code=403, detail="Permission denied")

    pattern = await _visible_pattern(db, project, pattern_id, user)

    rotation = (pattern.assignee_rotation or {}).get("user_ids") or []
    members = assignee_choices(
        await _project_svc.list_members(db, project), [pattern.template_assigned_to_id, *rotation]
    )
    lookups = await _lookups_context(db)

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/projects/recurring_pattern_form.html",
        context={
            "user": user,
            "active_page": "recurring",
            "active_project": project,
            "project": project,
            "mode": "edit",
            "pattern": pattern,
            "pattern_json": _pattern_summary(pattern),
            "members": members,
            "timezone_options": _TIMEZONE_OPTIONS,
            "default_timezone": await _default_timezone(user, db),
            **lookups,
        },
    )


@router.get(
    "/projects/{project_key}/recurring-patterns/{pattern_id}/",
    response_class=HTMLResponse,
)
async def recurring_detail(
    pattern_id: int,
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render a single recurring pattern: schedule, upcoming occurrences, instances."""

    if not await _can_view(user, project, db):
        raise HTTPException(status_code=403, detail="Permission denied")

    pattern = await _visible_pattern(db, project, pattern_id, user)

    can_manage = await _can_manage(user, project, db)

    # Upcoming occurrences preview (server-rendered for no-JS / SEO). Bound by
    # the pattern's lead time, capped at the server's configured maximum, so a
    # single page render can never expand an unbounded series.
    now = utcnow()
    window_end = now + timedelta(days=_pattern_svc.preview_window_days(pattern))
    all_occurrences = await _pattern_svc.upcoming_occurrences(db, pattern, now, window_end)
    upcoming = all_occurrences[:_PREVIEW_COUNT]
    # The refusal behind a generator skip is shown only to those who may manage the series.
    detailed = await may_see_skip_detail(db, user, project.id)
    skip_list = skip_views(await _pattern_svc.skipped_occurrences(db, pattern), detailed=detailed)
    skipped = [{"occurrence_at": skip.occurrence_at, "reason": skip_reason_label(skip)} for skip in skip_list]

    # Already-generated instances for this pattern (newest occurrence first).
    instance_stmt = (
        select(Issue)
        .where(Issue.recurring_pattern_id == pattern.id)
        .options(
            selectinload(Issue.status),
            selectinload(Issue.tracker),
            selectinload(Issue.assigned_to),
        )
        .order_by(Issue.original_occurrence_at.desc().nullslast())
    )
    # Only the instances the reader may see, as in the issue list.
    visibility = await _issue_svc.visible_issues_clause(db, user)
    if visibility is not None:
        instance_stmt = instance_stmt.where(visibility)
    instances = list((await db.execute(instance_stmt)).scalars().all())

    members = await _project_svc.list_members(db, project)
    lookups = await _lookups_context(db)

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/projects/recurring_pattern_detail.html",
        context={
            "user": user,
            "active_page": "recurring",
            "active_project": project,
            "project": project,
            "pattern": pattern,
            "pattern_json": _pattern_summary(pattern),
            "upcoming_occurrences": upcoming,
            "upcoming_total": len(all_occurrences),
            "skipped_occurrences": skipped,
            "skipped_limit": SKIPPED_LIST_LIMIT,
            "writers": await writer_names(db, user, pattern),
            "take_over_suggested": can_manage and take_over_suggested(skip_list, since=pattern.updated_at),
            "instances": instances,
            "can_manage_recurring": can_manage,
            "members": members,
            **lookups,
        },
    )
