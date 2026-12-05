"""Identity and lookups: who you are, projects, members, trackers, statuses and priorities."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.lookups import _list_lookups, _list_members, _list_projects, _whoami
from specivo.mcp.untrusted import UserText


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_whoami"],
    summary=(
        "Your own identity: user_id, login, display name, admin flag. Call it for your user_id before self-assigning "
        "(assigned_to_id)."
    ),
)
async def specivo_whoami() -> str:
    """Return the authenticated user's identity.

    Returns user_id, login, display_name, email, is_admin, and status.
    Call this to discover your own user_id for self-assignment.
    """
    async with _get_session_and_user() as (session, user):
        return await _whoami(session, user)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_list_projects"],
    summary=(
        "List the projects you can see: key, name, status. Project keys (e.g. ACME) are what other tools take as "
        "project_key."
    ),
)
async def specivo_list_projects(
    offset: Annotated[int, Field(description="Number of projects to skip (pagination).", ge=0)] = 0,
    limit: Annotated[int, Field(description="Max projects to return (1-100).", ge=1, le=100)] = 25,
) -> str:
    """List all projects visible to the authenticated user.

    Returns project key, name, and status (active/archived).
    """
    async with _get_session_and_user() as (session, user):
        return await _list_projects(session, user, offset, limit)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_list_lookups"],
    summary=(
        "List trackers, statuses, priorities and time activities with their IDs. Call it before creating or updating "
        "issues or logging time: IDs differ per instance, never guess them."
    ),
)
async def specivo_list_lookups() -> str:
    """List all trackers, statuses, priorities, and time entry activities with their IDs.

    Call this before specivo_create_issue or specivo_log_time to get valid ID values.
    IDs are instance-specific and must not be assumed or hardcoded.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_lookups(session, user)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_list_members"],
    summary="List a project's members with roles and user IDs (for assigned_to_id).",
)
async def specivo_list_members(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
) -> str:
    """List project members with their roles and user IDs.

    Use this to find assigned_to_id values for specivo_create_issue / specivo_update_issue.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_members(session, user, project_key)
