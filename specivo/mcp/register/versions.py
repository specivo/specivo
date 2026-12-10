"""Versions (releases): list, list their issues, create, update and delete."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.versions import (
    _create_version,
    _delete_version,
    _list_version_issues,
    _list_versions,
    _update_version,
)
from specivo.mcp.untrusted import UserText


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_list_versions"],
    summary="List a project's versions (releases) with ID, status and due date; the ID is fixed_version_id on issues.",
)
async def specivo_list_versions(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
) -> str:
    """List project versions/milestones with status and due dates.

    Use the version ID with specivo_create_issue(fixed_version_id=) or specivo_update_issue(fixed_version_id=).
    """
    async with _get_session_and_user() as (session, user):
        return await _list_versions(session, user, project_key)


@mcp.tool(
    user_text=UserText.CONTENT,
    annotations=TOOL_ANNOTATIONS["specivo_list_version_issues"],
    summary=(
        "List the issues of a version (version_id from specivo_list_versions; 0 = no version). fields: minimal, default"
        " or full."
    ),
    params={
        "version_id": "From specivo_list_versions; 0 = issues without a version.",
        "fields": "",
    },
)
async def specivo_list_version_issues(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    version_id: Annotated[
        int,
        Field(description="Version ID from list_versions. Use 0 for unversioned issues."),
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
    """List issues assigned to a version/release, or unversioned issues (version_id=0).

    Field levels control output verbosity to save tokens:
    - minimal: display_key and subject only
    - default: adds status, tracker, priority, assigned_to and the hours
    - full: adds description (first 200 chars), done_ratio, sprint_id, metadata

    At default and full, a 'Hours (N issues): estimated 40h, original 36h,
    remaining 12h, spent 30.5h' line under the header totals every issue of
    the version (not just this page), and each issue line ends with
    '[hours: est 4h, orig 4h, rem 2h, spent 1.5h]' (only the values it has).
    Spent is people's logged time, as the issue page's "Time logged" (no
    agent-logged entries or measured agent time), shown only with the
    view_time_entries permission.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_version_issues(session, user, project_key, version_id, fields, offset, limit)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_create_version"],
    summary="Create a version (release) in a project; status open (default), locked or closed; due_date YYYY-MM-DD.",
)
async def specivo_create_version(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    name: Annotated[str, Field(description="Version name, e.g. 'v1.2.0'.")],
    description: Annotated[str | None, Field(description="Version description.")] = None,
    status: Annotated[Literal["open", "locked", "closed"], Field(description="One of: open, locked, closed.")] = "open",
    due_date: Annotated[str | None, Field(description="Due date in YYYY-MM-DD format.")] = None,
) -> str:
    """Create a new version/milestone in a project.

    Status can be: open (default), locked, or closed.
    """
    from datetime import date

    parsed_date: date | None = date.fromisoformat(due_date) if due_date else None

    async with _get_session_and_user() as (session, user):
        return await _create_version(session, user, project_key, name, description, status, parsed_date)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_update_version"],
    summary=(
        "Update a version (version_id from specivo_list_versions); pass only the fields to change. due_date YYYY-MM-DD."
    ),
)
async def specivo_update_version(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    version_id: Annotated[int, Field(description="Version ID from specivo_list_versions.")],
    name: Annotated[str | None, Field(description="New version name.")] = None,
    description: Annotated[str | None, Field(description="New description.")] = None,
    status: Annotated[
        Literal["open", "locked", "closed"] | None, Field(description="One of: open, locked, closed.")
    ] = None,
    due_date: Annotated[str | None, Field(description="Due date in YYYY-MM-DD format.")] = None,
) -> str:
    """Update an existing version/milestone.

    Only pass fields you want to change.
    """
    from datetime import date

    parsed_date: date | None = date.fromisoformat(due_date) if due_date else None

    async with _get_session_and_user() as (session, user):
        return await _update_version(
            session,
            user,
            project_key,
            version_id,
            name,
            description,
            status,
            parsed_date,
        )


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_delete_version"],
    summary="Destructive: delete a version (version_id from specivo_list_versions). Refused while issues target it.",
)
async def specivo_delete_version(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    version_id: Annotated[int, Field(description="Version ID from specivo_list_versions.")],
) -> str:
    """Delete a version/milestone.

    Fails with an error message if any issues still reference this version.
    Reassign or clear fixed_version_id on those issues first.
    """
    async with _get_session_and_user() as (session, user):
        return await _delete_version(session, user, project_key, version_id)
