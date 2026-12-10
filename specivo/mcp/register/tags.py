"""Tags: the project's vocabulary and tagging issues and wiki pages."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.tags import _create_tag, _delete_tag, _list_tags, _tag, _update_tag
from specivo.mcp.untrusted import UserText


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_list_tags"],
    summary="List a project's tags with colors and usage counts. Call before tagging and reuse existing names.",
)
async def specivo_list_tags(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
) -> str:
    """List a project's tags with their colors and usage counts.

    Tags are flat, case-insensitively-unique labels shared by issues and wiki
    pages. Use a tag ID with specivo_update_tag / specivo_delete_tag.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_tags(session, user, project_key)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_create_tag"],
    summary=(
        "Create a project tag with an optional hex color. Needs manage_project; specivo_tag(op='add') also creates tags"
        " on the fly."
    ),
)
async def specivo_create_tag(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    name: Annotated[str, Field(description="Tag name (unique per project, case-insensitive).")],
    color: Annotated[str | None, Field(description="Optional hex color, e.g. '#4f9d6c'.")] = None,
) -> str:
    """Create a project tag. Requires the 'manage_project' permission.

    Members can also create tags on the fly via specivo_tag(op='add'); this
    tool is for explicit vocabulary curation.
    """
    async with _get_session_and_user() as (session, user):
        return await _create_tag(session, user, project_key, name, color)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_update_tag"],
    summary="Rename or recolor a tag (tag_id from specivo_list_tags). Needs manage_project.",
)
async def specivo_update_tag(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    tag_id: Annotated[int, Field(description="Tag ID from specivo_list_tags.")],
    name: Annotated[str | None, Field(description="New tag name.")] = None,
    color: Annotated[str | None, Field(description="New hex color, e.g. '#4f9d6c'.")] = None,
) -> str:
    """Rename or recolor a tag. Requires the 'manage_project' permission."""
    async with _get_session_and_user() as (session, user):
        return await _update_tag(session, user, project_key, tag_id, name, color)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_delete_tag"],
    summary="Destructive: delete a tag and detach it everywhere (tag_id from specivo_list_tags). Needs manage_project.",
)
async def specivo_delete_tag(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    tag_id: Annotated[int, Field(description="Tag ID from specivo_list_tags.")],
) -> str:
    """Delete a tag and detach it from all entities. Requires 'manage_project'."""
    async with _get_session_and_user() as (session, user):
        return await _delete_tag(session, user, project_key, tag_id)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_tag"],
    summary=(
        "Get, add, remove or set the tags on an issue ('ACME-12') or wiki page ('wiki:ACME/slug'). add/set create "
        "missing names; reuse names from specivo_list_tags."
    ),
    params={
        "target_ref": "'ACME-12' or 'wiki:ACME/slug'.",
        "op": "",
        "value": "A tag name or list; set: the full list.",
    },
)
async def specivo_tag(
    target_ref: Annotated[
        str,
        Field(
            description=(
                "Entity to tag: an issue ref ('ACME-12' or 'issue:ACME-12') or a wiki page ('wiki:ACME/some-slug')."
            ),
        ),
    ],
    op: Annotated[Literal["get", "add", "remove", "set"], Field(description="One of: get, add, remove, set.")],
    value: Annotated[
        Any,
        Field(
            default=None,
            description=(
                "Tag name or list of names. For 'set', the full desired list. "
                "Ignored for 'get'. New names are created on the fly for add/set."
            ),
        ),
    ] = None,
) -> str:
    """Read or mutate the tags on an issue or wiki page.

    Ops: get (list current tags), add (apply one or more, creating new tags as
    needed), remove (detach by name), set (replace the full tag set). Requires
    project access; mutations are recorded in the audit log.
    """
    async with _get_session_and_user() as (session, user):
        return await _tag(session, user, target_ref, op, value)
