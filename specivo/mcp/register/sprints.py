"""Sprints: list, list their issues, create, update, start and complete."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.sprints import (
    _complete_sprint,
    _create_sprint,
    _list_sprint_issues,
    _list_sprints,
    _start_sprint,
    _update_sprint,
)
from specivo.mcp.untrusted import UserText


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_list_sprints"],
    summary="List a project's sprints with ID, status and dates; the ID is sprint_id on issues.",
)
async def specivo_list_sprints(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
) -> str:
    """List sprints/iterations for a project with status and dates.

    Use sprint IDs with specivo_update_sprint, specivo_start_sprint, etc.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_sprints(session, user, project_key)


@mcp.tool(
    user_text=UserText.CONTENT,
    annotations=TOOL_ANNOTATIONS["specivo_list_sprint_issues"],
    summary=(
        "List the issues of a sprint (sprint_id from specivo_list_sprints; 0 = backlog). fields: minimal, default or "
        "full."
    ),
    params={
        "sprint_id": "From specivo_list_sprints; 0 = backlog.",
        "fields": "",
    },
)
async def specivo_list_sprint_issues(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    sprint_id: Annotated[
        int,
        Field(description="Sprint ID from list_sprints. Use 0 for backlog (unassigned)."),
    ],
    fields: Annotated[
        Literal["minimal", "default", "full"],
        Field(
            description=(
                "Field level: 'minimal' (key+subject), "
                "'default' (+status/tracker/priority/assignee/hours), "
                "'full' (+description/done/metadata)."
            ),
        ),
    ] = "default",
    offset: Annotated[int, Field(description="Number of issues to skip (pagination).", ge=0)] = 0,
    limit: Annotated[int, Field(description="Max issues to return (1-100).", ge=1, le=100)] = 25,
) -> str:
    """List issues in a specific sprint, or backlog issues (sprint_id=0).

    Field levels control output verbosity to save tokens:
    - minimal: display_key and subject only — cheapest for LLMs that just need IDs
    - default: adds status, tracker, priority, assigned_to — like list_issues — and the hours
    - full: adds description (first 200 chars), done_ratio, sprint_id, version_id, metadata

    At default and full, a 'Hours (N issues): estimated 40h, original 36h,
    remaining 12h, spent 30.5h' line under the header totals every issue of
    the sprint or backlog (not just this page), and each issue line ends with
    '[hours: est 4h, orig 4h, rem 2h, spent 1.5h]' (only the values it has).
    Spent is people's logged time, as the issue page's "Time logged" (no
    agent-logged entries or measured agent time), shown only with the
    view_time_entries permission.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_sprint_issues(session, user, project_key, sprint_id, fields, offset, limit)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_create_sprint"],
    summary="Create a sprint (starts as planned); dates YYYY-MM-DD.",
)
async def specivo_create_sprint(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    name: Annotated[str, Field(description="Sprint name, e.g. 'Sprint 5 — Route Optimization'.")],
    goal: Annotated[str | None, Field(description="Sprint goal text.")] = None,
    start_date: Annotated[str | None, Field(description="Start date in YYYY-MM-DD format.")] = None,
    end_date: Annotated[str | None, Field(description="End date in YYYY-MM-DD format.")] = None,
) -> str:
    """Create a new sprint in a project. Status starts as 'planned'."""
    from datetime import date

    parsed_start: date | None = date.fromisoformat(start_date) if start_date else None
    parsed_end: date | None = date.fromisoformat(end_date) if end_date else None

    async with _get_session_and_user() as (session, user):
        return await _create_sprint(session, user, project_key, name, goal, parsed_start, parsed_end)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_update_sprint"],
    summary="Update a sprint's name, goal or dates (YYYY-MM-DD); sprint_id from specivo_list_sprints.",
)
async def specivo_update_sprint(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    sprint_id: Annotated[int, Field(description="Sprint ID from specivo_list_sprints.")],
    name: Annotated[str | None, Field(description="New sprint name.")] = None,
    goal: Annotated[str | None, Field(description="New sprint goal.")] = None,
    start_date: Annotated[str | None, Field(description="Start date in YYYY-MM-DD format.")] = None,
    end_date: Annotated[str | None, Field(description="End date in YYYY-MM-DD format.")] = None,
) -> str:
    """Update an existing sprint. Only pass fields you want to change."""
    from datetime import date

    parsed_start: date | None = date.fromisoformat(start_date) if start_date else None
    parsed_end: date | None = date.fromisoformat(end_date) if end_date else None

    async with _get_session_and_user() as (session, user):
        return await _update_sprint(session, user, project_key, sprint_id, name, goal, parsed_start, parsed_end)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_start_sprint"],
    summary="Start a planned sprint; only one sprint per project can be active.",
)
async def specivo_start_sprint(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    sprint_id: Annotated[int, Field(description="Sprint ID to start.")],
) -> str:
    """Start a planned sprint (transitions to 'active').

    Only one sprint per project can be active at a time.
    Fails if another sprint is already active. Each issue in the sprint gets a
    "sprint started" entry in its history, by the calling user.
    """
    async with _get_session_and_user() as (session, user):
        return await _start_sprint(session, user, project_key, sprint_id)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_complete_sprint"],
    summary=(
        "Complete the active sprint: unfinished issues move to move_incomplete_to_sprint_id (another open sprint of the"
        " project) or to the backlog. Records a velocity snapshot."
    ),
    params={
        "move_incomplete_to_sprint_id": "Sprint for unfinished issues; omit for the backlog.",
    },
)
async def specivo_complete_sprint(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    sprint_id: Annotated[int, Field(description="Sprint ID to complete.")],
    move_incomplete_to_sprint_id: Annotated[
        int | None,
        Field(
            description="Sprint ID to move incomplete issues to: another active or planned sprint of the same "
            "project. Null = move to backlog."
        ),
    ] = None,
) -> str:
    """Complete an active sprint (transitions to 'completed').

    Incomplete issues are moved to the specified sprint, or to the backlog if null.
    The target must be another active or planned sprint of the same project; an
    unknown, completed or other-project sprint, or the sprint itself, is refused
    and nothing changes. Builds a velocity snapshot with total and completed issue
    counts. Issues that stay get a "sprint completed" history entry and moved
    issues a sprint change, by the calling user.
    """
    async with _get_session_and_user() as (session, user):
        return await _complete_sprint(session, user, project_key, sprint_id, move_incomplete_to_sprint_id)
