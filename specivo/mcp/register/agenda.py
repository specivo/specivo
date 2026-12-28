"""The agenda: what is scheduled between two dates for you, a project or a person."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from specivo.core.time_window import SINCE, UNTIL, WINDOW_DOCS
from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.tools.agenda import _agenda
from specivo.mcp.untrusted import UserText
from specivo.services.calendar_model import MAX_KINDS, MAX_SCOPE_CHARS

#: The longest comma-separated kinds text: room for MAX_KINDS of the longest kind names.
MAX_KINDS_CHARS = MAX_KINDS * 16


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_agenda"],
    summary=(
        "Scheduled items by day (default: the next 7 days) for me, project:KEY or user:<login>: issues due or "
        "starting, versions, sprints, recurring tasks, with overdue and at-risk markers."
    ),
    params={
        "since": "ISO date; default today.",
        "until": "Date (whole day) or date-time (exclusive); default since + 7 days.",
        "scope": "",
        "kinds": "Default: all but issue_span; a list or one comma-separated text.",
        "format": "",
    },
)
async def specivo_agenda(
    since: Annotated[str | None, Field(description="From this day on. " + WINDOW_DOCS[SINCE])] = None,
    until: Annotated[
        str | None, Field(description="Up to this day. " + WINDOW_DOCS[UNTIL] + " At most 366 days after since.")
    ] = None,
    scope: Annotated[
        str,
        Field(
            description=(
                "me (default: your assigned issues, versions and sprints of their projects, recurring tasks "
                "assigned to you, meetings you take part in, requests you are responsible for), "
                "project:KEY (items you may see) or user:<login> (another person, limited to what you may see; "
                "no requests)."
            ),
            max_length=MAX_SCOPE_CHARS,
        ),
    ] = "me",
    kinds: Annotated[
        Annotated[list[Annotated[str, Field(max_length=MAX_KINDS_CHARS)]], Field(max_length=MAX_KINDS)]
        | Annotated[str, Field(max_length=MAX_KINDS_CHARS)]
        | None,
        Field(
            description=(
                "Only these kinds (default: all but issue_span): issue_due, issue_start, issue_span (an issue "
                "from start to due as one item), version, sprint, recurring (occurrences not generated yet), "
                "meeting (meetings and meeting series occurrences), request (chat reply deadlines). A list or "
                f"comma-separated text; at most {MAX_KINDS}."
            ),
        ),
    ] = None,
    format: Annotated[
        Literal["text", "json"],
        Field(description="'text' (default; grouped by day) or 'json' (every field)."),
    ] = "text",
) -> str:
    """The agenda: what is scheduled in a window, grouped by day in your time zone.

    Text lists each day (``2026-12-03 Thu``) with one line per item:
    ``due   ACME-41 Export invoices [In Progress] !due_after_version(1.4.0: 2026-12-01)``;
    ``start``, ``version``, ``sprint`` (with its range) and ``recur`` (a
    recurring task's next occurrence, not yet an issue) likewise. It ends with
    ``Overdue (N): ACME-17 (due 2026-11-28), ...``: open issues due before the
    window. JSON has every item with ``ref`` (ACME-12, meeting:ACME/12,
    version:ACME/1.4.0, sprint:ACME/Sprint 12, pattern:ACME/3 for a recurring
    task, or chat:ACME/3#p7 for a request's first message), ``url``,
    ``date``, ``start``/``end`` (ISO texts) and the same typed in
    ``start_date``/``end_date`` (all-day) or ``start_at``/``end_at`` (timed),
    ``status``, ``at_risk`` and ``markers``, plus ``overdue`` and
    ``truncated``.

    Markers: ``overdue`` (an open issue due before today or a request past its due time),
    ``due_after_version`` and ``due_after_sprint`` (due after the target
    version's date or the sprint's end), ``starts_before_predecessor_ends``
    (a broken precedes relation; fix it with specivo_reschedule),
    ``version_overdue`` (an open version past its date with open issues).
    Any marker but overdue makes the item at risk.

    Only what you may see is listed or counted. A project or person you may
    not see answers like one that does not exist. At most 2,000 items
    (``truncated``) and 366 days; read-only.
    """
    async with _get_session_and_user() as (session, user):
        return await _agenda(session, user, since, until, scope, kinds, format)
