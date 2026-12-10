"""Scheduling: reschedule an issue and the issues that follow it, with a preview."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.scheduling import _reschedule
from specivo.mcp.untrusted import UserText


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_reschedule"],
    summary=(
        "Change an issue's dates and move its followers (precedes). dry_run=true prints the plan and a plan_token; "
        "apply with dry_run=false and that token (all or nothing)."
    ),
    params={
        "start_date": "YYYY-MM-DD; omit to keep; due_date the same.",
        "due_date": "",
        "mode": "push (only on overlap) or shift (same days).",
        "dry_run": "False applies the plan.",
        "plan_token": "From the dry run; needed with dry_run=false.",
    },
)
async def specivo_reschedule(
    issue_ref: Annotated[str, Field(description="Display key of the issue whose dates change, e.g. ACME-12.")],
    start_date: Annotated[
        str | None, Field(description="New start date, ISO YYYY-MM-DD. Omit to keep the current one.")
    ] = None,
    due_date: Annotated[
        str | None, Field(description="New due date, ISO YYYY-MM-DD. Omit to keep the current one.")
    ] = None,
    mode: Annotated[
        Literal["push", "shift"],
        Field(
            description=(
                "push (default): a follower moves only when it would start before its predecessor ends (plus the "
                "relation's delay). shift: every follower moves by the same number of days, earlier or later."
            )
        ),
    ] = "push",
    dry_run: Annotated[bool, Field(description="True (default): only print the plan. False: apply it.")] = True,
    plan_token: Annotated[
        str | None, Field(description="The plan_token a dry run printed; required with dry_run=false.")
    ] = None,
) -> str:
    """Reschedule an issue and the issues that follow it, previewing first.

    With dry_run=true nothing changes: the answer lists every move as
    ``ACME-14 2026-12-06..2026-12-10 -> 2026-12-09..2026-12-13 (follows ACME-12, delay 0): subject``,
    the issues that block it (``blocked: ACME-15 (reason)``), the conflicts
    it leaves and a plan_token. Issues you may not see are never named: a
    follower whose dates depend on one is a ``may move: ACME-16`` line
    without dates, and a ``hidden:`` line says such issues follow.
    Call again with the same issue_ref, dates and mode, dry_run=false and
    that plan_token to apply exactly that plan. Each follower keeps its
    duration; closed issues do not move; parents follow their children.

    All or nothing: while anything is blocked, or an issue you may not see
    would have to move, the apply is refused (cascade_blocked) and nothing
    changes; use specivo_update_issue to change
    only this issue. If the issues changed since the dry run the apply is
    refused (plan_changed): run the dry run again. Needs edit_issues on every
    issue that moves; an agent working for a person also needs that person
    to be allowed. Dates are plain calendar dates (no time zone).
    """
    async with _get_session_and_user() as (session, user):
        return await _reschedule(session, user, issue_ref, start_date, due_date, mode, dry_run, plan_token)
