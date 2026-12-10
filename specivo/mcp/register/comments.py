"""Issue comments: add and list."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.comments import _add_comment, _list_comments
from specivo.mcp.untrusted import UserText


@mcp.tool(
    user_text=UserText.NONE,
    annotations=TOOL_ANNOTATIONS["specivo_add_comment"],
    summary="Add a comment (Markdown) to an issue's history.",
)
async def specivo_add_comment(
    issue_ref: Annotated[str, Field(description="Display key, e.g. ACME-12.")],
    notes: Annotated[str, Field(description="Comment text (Markdown supported).")],
) -> str:
    """Add a comment (journal note) to an issue.

    The comment appears in the issue's history/activity feed.
    """
    async with _get_session_and_user() as (session, user):
        return await _add_comment(session, user, issue_ref, notes)


@mcp.tool(
    user_text=UserText.CONTENT,
    annotations=TOOL_ANNOTATIONS["specivo_list_comments"],
    summary="List an issue's comments, newest first, paginated. include_changes=true lists field changes too.",
    params={
        "order": "",
        "include_changes": "Also list field changes.",
    },
)
async def specivo_list_comments(
    issue_ref: Annotated[str, Field(description="Display key, e.g. ACME-12.")],
    limit: Annotated[int, Field(description="Max comments to return (1..50).", ge=1, le=50)] = 10,
    offset: Annotated[int, Field(description="Pagination offset (>=0).", ge=0)] = 0,
    order: Annotated[Literal["asc", "desc"], Field(description="Order by created_at: 'asc' or 'desc'.")] = "desc",
    include_changes: Annotated[
        bool,
        Field(description="Also list field-change entries, each change with record names next to ids."),
    ] = False,
) -> str:
    """List comments on an issue, paginated.

    Pure field-change journals are excluded; only real user comments are
    returned, with text or with files. Each comment lists its attached files
    you may open: name, size, type, attachment id and download URL. Use
    specivo_show_issue to see the total count first, then page through with
    limit/offset. With include_changes=true the whole
    history is listed: each field change as "status_id: New (id 1) ->
    In Progress (id 2)", naming only records you may see.
    """
    async with _get_session_and_user() as (session, user):
        return await _list_comments(session, user, issue_ref, limit, offset, order, include_changes)
