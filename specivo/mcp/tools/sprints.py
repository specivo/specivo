"""MCP tools: sprints and their issues."""

from __future__ import annotations

from datetime import date

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from specivo.core.exceptions import (
    NotFoundError,
    ValidationError,
)
from specivo.mcp.tools._common import _get_project, _issue_svc, _log_tool, _require_permission, _sprint_svc
from specivo.mcp.tools.issue_listing import issue_listing_lines
from specivo.mcp.untrusted import one_line
from specivo.models.user import User
from specivo.schemas.sprint import SprintCreate, SprintUpdate
from specivo.services import agent_write_guard
from specivo.services.permission_service import Permission
from specivo.services.security_audit_service import AuditEvent


async def _list_sprints(session: AsyncSession, user: User, project_key: str) -> str:
    project = await _get_project(session, user, project_key)
    await _require_permission(session, user, project.id, "view_issues")
    sprints = await _sprint_svc.list_for_project(session, project.id)
    velocity = await _sprint_svc.velocity_for(session, sprints, user)
    lines = [f"Sprints for {project.key} ({len(sprints)} total):", ""]
    for s in sprints:
        dates = ""
        if s.start_date and s.end_date:
            dates = f"  {s.start_date} → {s.end_date}"
        elif s.start_date:
            dates = f"  {s.start_date} → ?"
        vel = ""
        snap = velocity.get(s.id)
        if snap:
            vel = f" | velocity: {snap['completed_issues']} completed"
        lines.append(f"  [{s.id}] {one_line(s.name)} ({s.status}){dates}{vel}")
    if not sprints:
        lines.append("  (none)")
    await _log_tool(
        session,
        user,
        AuditEvent.RESOURCE_ACCESS,
        "list_sprints",
        {"project_key": project_key},
        project_id=project.id,
    )
    return "\n".join(lines)


async def _create_sprint(
    session: AsyncSession,
    user: User,
    project_key: str,
    name: str,
    goal: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> str:
    project = await _get_project(session, user, project_key)
    await _require_permission(session, user, project.id, Permission.MANAGE_SPRINTS)
    await agent_write_guard.project_setup_write(session, user, Permission.MANAGE_SPRINTS, project.id)
    data = SprintCreate(name=name, goal=goal, start_date=start_date, end_date=end_date)
    sprint = await _sprint_svc.create(session, project, data)
    await session.flush()
    await _log_tool(
        session,
        user,
        AuditEvent.SPRINT_CREATED,
        "create_sprint",
        {"project_key": project_key, "name": name, "sprint_id": sprint.id},
        project_id=project.id,
    )
    return f"Created sprint '{one_line(sprint.name)}' (ID: {sprint.id}) in {project.key}. Status: {sprint.status}"


async def _update_sprint(
    session: AsyncSession,
    user: User,
    project_key: str,
    sprint_id: int,
    name: str | None = None,
    goal: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> str:
    project = await _get_project(session, user, project_key)
    await _require_permission(session, user, project.id, Permission.MANAGE_SPRINTS)
    await agent_write_guard.project_setup_write(session, user, Permission.MANAGE_SPRINTS, project.id)
    sprint = await _sprint_svc.get_by_id(session, sprint_id)
    if sprint.project_id != project.id:
        raise NotFoundError(message="Sprint not found in this project")
    data = SprintUpdate(name=name, goal=goal, start_date=start_date, end_date=end_date)
    sprint = await _sprint_svc.update(session, sprint, data)
    await session.flush()
    await _log_tool(
        session,
        user,
        AuditEvent.SPRINT_UPDATED,
        "update_sprint",
        {"project_key": project_key, "sprint_id": sprint_id},
        project_id=project.id,
    )
    return f"Updated sprint '{one_line(sprint.name)}' (ID: {sprint.id}). Status: {sprint.status}"


async def _start_sprint(
    session: AsyncSession,
    user: User,
    project_key: str,
    sprint_id: int,
) -> str:
    project = await _get_project(session, user, project_key)
    await _require_permission(session, user, project.id, Permission.MANAGE_SPRINTS)
    await agent_write_guard.project_setup_write(session, user, Permission.MANAGE_SPRINTS, project.id)
    sprint = await _sprint_svc.get_by_id(session, sprint_id)
    if sprint.project_id != project.id:
        raise NotFoundError(message="Sprint not found in this project")
    sprint = await _sprint_svc.start_sprint(session, sprint, user)
    await session.flush()
    await _log_tool(
        session,
        user,
        AuditEvent.RESOURCE_ACCESS,
        "start_sprint",
        {"project_key": project_key, "sprint_id": sprint_id},
        project_id=project.id,
    )
    return (
        f"Started sprint '{one_line(sprint.name)}' (ID: {sprint.id}). Status: active, start_date: {sprint.start_date}"
    )


async def _complete_sprint(
    session: AsyncSession,
    user: User,
    project_key: str,
    sprint_id: int,
    move_incomplete_to_sprint_id: int | None = None,
) -> str:
    project = await _get_project(session, user, project_key)
    await _require_permission(session, user, project.id, Permission.MANAGE_SPRINTS)
    await agent_write_guard.project_setup_write(session, user, Permission.MANAGE_SPRINTS, project.id)
    sprint = await _sprint_svc.get_by_id(session, sprint_id)
    if sprint.project_id != project.id:
        raise NotFoundError(message="Sprint not found in this project")
    sprint = await _sprint_svc.complete_sprint(session, sprint, user, move_to_sprint_id=move_incomplete_to_sprint_id)
    await session.flush()
    vel = (await _sprint_svc.velocity_for(session, [sprint], user))[sprint.id] or {}
    await _log_tool(
        session,
        user,
        AuditEvent.RESOURCE_ACCESS,
        "complete_sprint",
        {"project_key": project_key, "sprint_id": sprint_id, "velocity": vel},
        project_id=project.id,
    )
    return (
        f"Completed sprint '{one_line(sprint.name)}' (ID: {sprint.id}).\n"
        f"Total issues: {vel.get('total_issues', '?')}, "
        f"Completed: {vel.get('completed_issues', '?')}"
    )


async def _list_sprint_issues(
    session: AsyncSession,
    user: User,
    project_key: str,
    sprint_id: int,
    fields: str = "default",
    offset: int = 0,
    limit: int = 25,
) -> str:
    """List issues belonging to a sprint (or backlog if sprint_id=0)."""
    from specivo.models.issue import Issue

    project = await _get_project(session, user, project_key)
    await _require_permission(session, user, project.id, "view_issues")

    if fields not in ("minimal", "default", "full"):
        raise ValidationError("fields must be one of: minimal, default, full", field="fields")

    limit = max(1, min(limit, 100))

    is_backlog = sprint_id == 0

    if is_backlog:
        # The clause backlog_issues narrows by, so the totals cover the listed issues.
        base_where = [Issue.project_id == project.id, Issue.sprint_id.is_(None)]
        visibility = await _issue_svc.visible_issues_clause(session, user)
        if visibility is not None:
            base_where.append(visibility)
        issues, total = await _sprint_svc.backlog_issues(
            session,
            project.id,
            user,
            offset=offset,
            limit=limit,
        )
        header = f"Backlog issues for {project.key} ({total} total, showing {offset}..{offset + len(issues)}):"
    else:
        # Validate sprint belongs to project
        sprint = await _sprint_svc.get_by_id(session, sprint_id)
        if sprint.project_id != project.id:
            raise NotFoundError(message="Sprint not found in this project")

        # Query the issues of this sprint the caller may see
        base_where = [Issue.project_id == project.id, Issue.sprint_id == sprint_id]
        visibility = await _issue_svc.project_visible_issues_clause(session, user, project)
        if visibility is not None:
            base_where.append(visibility)

        count_result = await session.execute(select(func.count(Issue.id)).where(*base_where))
        total = count_result.scalar_one()

        stmt = (
            select(Issue)
            .where(*base_where)
            .options(
                selectinload(Issue.status),
                selectinload(Issue.tracker),
                selectinload(Issue.priority),
                selectinload(Issue.assigned_to),
            )
            .order_by(Issue.id.asc())
            .offset(offset)
            .limit(limit)
        )
        result = await session.execute(stmt)
        issues = list(result.scalars().all())
        shown = f"showing {offset}..{offset + len(issues)}"
        header = f'Issues in Sprint {sprint.id} "{one_line(sprint.name)}" ({total} total, {shown}):'

    lines = [header]
    lines.extend(
        await issue_listing_lines(
            session, user, project, issues, fields=fields, total=total, all_ids=select(Issue.id).where(*base_where)
        )
    )

    await _log_tool(
        session,
        user,
        AuditEvent.RESOURCE_ACCESS,
        "list_sprint_issues",
        {"project_key": project_key, "sprint_id": sprint_id, "fields": fields},
        project_id=project.id,
    )
    return "\n".join(lines)
