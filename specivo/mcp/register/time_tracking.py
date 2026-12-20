"""Time tracking: log time and the per-user timer."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.time_tracking import _log_time, _timer
from specivo.mcp.untrusted import UserText


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_log_time"],
    summary=(
        "Log time on a project and optionally an issue. activity_id comes from specivo_list_lookups; spent_on is "
        "YYYY-MM-DD (default today)."
    ),
    params={
        "issue_ref": "Optional issue key, e.g. ACME-12.",
    },
)
async def specivo_log_time(
    project_key: Annotated[str, Field(description="Uppercase project identifier, e.g. ACME.")],
    hours: Annotated[float, Field(description="Decimal hours, e.g. 1.5 for 90 minutes.")],
    activity_id: Annotated[int, Field(description="Activity ID from specivo_list_lookups.")],
    issue_ref: Annotated[str | None, Field(description="Optional issue display key, e.g. ACME-12.")] = None,
    comments: Annotated[str | None, Field(description="Description of work performed.")] = None,
    spent_on: Annotated[str | None, Field(description="ISO date YYYY-MM-DD. Defaults to today.")] = None,
) -> str:
    """Log time against a project and optionally a specific issue.

    Call specivo_list_lookups first to get a valid activity_id.

    For a person's own time, and for an agent whose client has no ai-usage
    reporter. When a reporter measures your sessions, do not log your own
    working time: it is measured and shown on the issue's Time tab and in the
    reports. An entry an agent logs is marked as agent-logged, shown as an
    estimate, and never counted in people's hours or added to measured time.
    Needs log_time on the project; reading logged time needs
    view_time_entries (the seeded Agent role has both).
    """
    from datetime import date
    from decimal import Decimal

    parsed_date: date | None = date.fromisoformat(spent_on) if spent_on else None

    async with _get_session_and_user() as (session, user):
        return await _log_time(
            session,
            user,
            project_key,
            Decimal(str(hours)),
            activity_id,
            issue_ref,
            comments,
            parsed_date,
        )


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_timer"],
    summary=(
        "Your own timer: op get, start (issue_ref; a running timer is stopped and logged first), stop (logs the time, "
        "with activity and comments) or discard (logs nothing). start/stop need log_time."
    ),
    params={
        "op": "",
        "issue_ref": "start: the issue, e.g. ACME-12.",
        "activity": "stop: activity name or ID (specivo_list_lookups).",
        "comments": "start: a note; stop: the time entry comment.",
    },
)
async def specivo_timer(
    op: Annotated[Literal["get", "start", "stop", "discard"], Field(description="One of: get, start, stop, discard.")],
    issue_ref: Annotated[
        str | None,
        Field(description="Issue display key to time, e.g. ACME-12. Required for 'start', ignored otherwise."),
    ] = None,
    activity: Annotated[
        str | None,
        Field(
            description=(
                "For 'stop': the activity name or ID from specivo_list_lookups. Defaults to the instance's "
                "default activity."
            ),
        ),
    ] = None,
    comments: Annotated[
        str | None,
        Field(description="For 'start': a note kept with the timer. For 'stop': the time entry's comment."),
    ] = None,
) -> str:
    """Read or drive your own running timer (one per user).

    Ops: get (what runs and for how long); start (on issue_ref; a timer that
    is already running is stopped first and its time logged with the default
    activity, or discarded when you may no longer log time where it ran; the
    reply says which); stop (logs the elapsed time, capped at the instance limit,
    with activity and comments); discard (drops the timer, logs nothing).
    start and stop require ``log_time`` on the project; a timer that can no
    longer be logged is discarded when stopped. Calls are audited.

    Like specivo_log_time, this is for a person's own time and for agents whose
    client has no ai-usage reporter; when a reporter measures your sessions, do
    not time your own work.
    """
    async with _get_session_and_user() as (session, user):
        return await _timer(session, user, op, issue_ref, activity, comments)
