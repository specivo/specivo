"""Notifications for agents: list, count, read and done."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.notifications import _notifications
from specivo.mcp.untrusted import UserText


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_notifications"],
    summary=(
        "What needs your attention: your notifications (assigned, mentions, watched issues). op list (unread, "
        "newest first), count, read or done (ids or issue_ref), read_all."
    ),
    params={
        "op": "",
        "state": "",
        "kind": "list: e.g. mention, assignment, comment, meeting, conversation.",
        "project_key": "list, count, read_all: only this project.",
        "issue_ref": "list, read, done: only this issue, e.g. ACME-12.",
        "ids": "read, done: ids from op='list'.",
        "limit": "",
        "cursor": "list: next page, from the previous list.",
    },
)
async def specivo_notifications(
    op: Annotated[
        Literal["list", "count", "read", "done", "read_all"],
        Field(description="One of: list, count, read, done, read_all."),
    ] = "list",
    state: Annotated[
        Literal["unread", "inbox", "done", "all"],
        Field(
            description=(
                "For 'list': unread (default; not read and not done), inbox (everything not done), done, or all."
            ),
        ),
    ] = "unread",
    kind: Annotated[
        str | list[str] | None,
        Field(
            description=(
                "For 'list': one kind or a list of kinds: mention, assignment, new_issue, comment, status_change, "
                "issue_change, meeting, conversation, system. Omit for every kind."
            ),
        ),
    ] = None,
    project_key: Annotated[
        str | None,
        Field(
            description=(
                "For 'list', 'count' and 'read_all': only notifications of this project. A project you cannot "
                "see is 'not found'."
            ),
        ),
    ] = None,
    issue_ref: Annotated[
        str | None,
        Field(
            description=(
                "For 'list': only this issue's notifications. For 'read' and 'done' (instead of ids): mark this "
                "issue's notifications, e.g. after you handled it. An issue you cannot see is 'not found'."
            ),
        ),
    ] = None,
    ids: Annotated[
        list[int] | None,
        Field(
            description=(
                "For 'read' and 'done' (instead of issue_ref): notification ids from op='list', at most 500. Ids "
                "that are not yours, or outside your API key's projects, are skipped."
            ),
        ),
    ] = None,
    limit: Annotated[
        int,
        Field(description="For 'list': how many notifications to return, 1-50.", ge=1, le=50),
    ] = 10,
    cursor: Annotated[
        str | None,
        Field(
            description=(
                "For 'list': the cursor a previous list printed ('More rows: ... cursor=...'), with the same "
                "filters, for the next page."
            ),
        ),
    ] = None,
) -> str:
    """Your own notifications: what needs your attention, and marking it handled.

    Ops: list (the default: unread notifications, newest first, one line each
    with the id, state, kind and reason, the issue key and subject, the title
    and the age; filter with state, kind, project_key, issue_ref and limit;
    when more rows match, the last line gives the cursor for the next page);
    count (unread in total and per kind, optionally in project_key); read and
    done (with ids or issue_ref; done also marks read and removes the row from
    the inbox); read_all (every unread notification, optionally only in
    project_key). A notification about an issue you can no longer see is listed
    as inaccessible, without its issue or names. Only your own notifications are
    read or changed, and an API key limited to projects reaches only theirs.
    Call op='list' when you start or resume work, and op='read' with the
    issue_ref after handling an item. Repeating read or done changes nothing
    more. Changes are audited.
    """
    async with _get_session_and_user() as (session, user):
        return await _notifications(session, user, op, state, kind, project_key, issue_ref, ids, limit, cursor)
