"""MCP tool of the ``conversations`` toolset for the two reports about conversations with clients."""

from __future__ import annotations

from typing import TYPE_CHECKING

from specivo.conversations.schemas.request import RequestNumbers
from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.mcp.tools._common import _echo
from specivo.mcp.tools.conversations import log_call
from specivo.mcp.tools.meeting_common import local, person, zone_of
from specivo.mcp.untrusted import name_in_line, one_line
from specivo.schemas.conversation_report import ClientActivity
from specivo.services import conversation_reports

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project
    from specivo.models.user import User

#: The longest period of each report, in days.
REPORTS = {
    "requests": conversation_reports.MAX_PERIOD_DAYS,
    "client_activity": conversation_reports.MAX_ACTIVITY_DAYS,
}


async def _conversation_report(
    session: AsyncSession, user: User, project_key: str, report: str, days: int | None = None
) -> str:
    """One of the reports as text; see ``specivo_conversation_report``."""
    if report not in REPORTS:
        raise ValidationError(message=f"Invalid report. Must be one of: {', '.join(REPORTS)}", field="report")
    if days is not None and not 1 <= days <= REPORTS[report]:
        raise ValidationError(message=f"days must be between 1 and {REPORTS[report]} here", field="days")
    try:
        project = await conversation_reports.find_project_for(session, project_key.strip(), user)
    except NotFoundError:
        raise NotFoundError(f"Project '{_echo(project_key)}' not found") from None
    build = _requests if report == "requests" else _activity
    lines = await build(session, user, project, days)
    await log_call(
        session, user, "conversation_report", project.id, project_key=project.key, op="report", report=report
    )
    return "\n".join(lines)


def _numbers(row: RequestNumbers) -> str:
    facts = [f"open {row.open}", f"overdue {row.overdue}"]
    if row.oldest_open_hours is not None:
        facts.append(f"oldest open {row.oldest_open_hours} h")
    facts += [f"answered {row.answered}", f"linked {row.linked}", f"dismissed {row.dismissed}"]
    if row.median_answer_hours is not None:
        facts.append(f"median first answer {row.median_answer_hours} h")
    return ", ".join(facts)


async def _requests(session: AsyncSession, user: User, project: Project, days: int | None) -> list[str]:
    out = await conversation_reports.request_report(
        session, project, user, days=days or conversation_reports.DEFAULT_PERIOD_DAYS
    )
    clients = [(name_in_line(r.client.name) if r.client else "no client", r) for r in out.clients]
    people = [(person(r.assignee), r) for r in out.assignees]
    return [
        f"Requests in {project.key}, {out.from_} to {out.to} ({out.timezone}). Open and overdue: now; the rest: "
        "requests that began in the period. Hours are working hours.",
        f"Total: {_numbers(out.total)}",
        "By client:",
        *(f"- {name}: {_numbers(row)}" for name, row in clients),
        "By assignee:",
        *(f"- {name}: {_numbers(row)}" for name, row in people),
    ]


def _activity_line(item: ClientActivity, zone: str) -> str:
    marks = [m for m, on in (("SILENT", item.silent), ("no chat you can open", item.no_visible_chat)) if on]
    last = f"; last message {local(item.last_message_at, zone)}" if item.last_message_at else ""
    marked = f" [{', '.join(marks)}]" if marks else ""
    return (
        f"- {name_in_line(item.client.name)} ({one_line(item.client.key)}){marked}: "
        f"{item.new_issues} new issues, {item.status_changes} status changes, {item.comments} comments; "
        f"messages: {item.client_messages} by the client, {item.staff_messages} by staff{last}"
    )


async def _activity(session: AsyncSession, user: User, project: Project, days: int | None) -> list[str]:
    out = await conversation_reports.client_activity(
        session, project, user, days or conversation_reports.DEFAULT_ACTIVITY_DAYS
    )
    zone = zone_of(user.timezone)
    return [
        f"Clients of {project.key}, the last {out.days} days (times in {zone}). SILENT: issues changed, but "
        "nobody wrote in the chats you may open; perhaps the conversation happened elsewhere.",
        *(_activity_line(item, zone) for item in out.items),
        *([] if out.items else ["No clients."]),
    ]
