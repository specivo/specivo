"""The two reports about conversations with clients (``specivo.services.conversation_reports``), as pages.

- ``/projects/{key}/reports/conversation-requests/``: how requests are
  handled, by client and by assignee, of a period (``from``, ``to``).
- ``/projects/{key}/reports/client-activity/``: what happened to each client's
  issues against what was said in its chats, over the last ``days``.

They count only chats the reader may open and issues they may see, and are
404 for who may read neither. A bad period comes back in the form with what is wrong.
"""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import ValidationError
from specivo.core.i18n import get_locale
from specivo.core.i18n import gettext as _
from specivo.services import conversation_reports
from specivo.services.conversation_urls import client_activity_url, request_report_url, requests_url
from specivo.web.conversation_pages_base import nav, render
from specivo.web.deps import ProjectForReader, WebUser
from specivo.web.request_view import hours_label

if TYPE_CHECKING:
    from specivo.schemas.conversation_report import ConversationRequestReport

router = APIRouter(tags=["web-conversations"], include_in_schema=False)

#: What the window picker of the client activity offers, in days.
WINDOWS = (7, 14, 30, 90, 180)
_YEARS = range(2000, 2101)


def _day(raw: str, field: str) -> date | None:
    if not raw.strip():
        return None
    try:
        day = date.fromisoformat(raw.strip())
    except ValueError:
        day = None
    if day is None or day.year not in _YEARS:
        raise ValidationError(_("Enter a date"), field=field)
    return day


@router.get("/projects/{project_key}/reports/conversation-requests/", response_class=HTMLResponse)
async def request_report(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    first: str = Query("", alias="from", max_length=20),
    last: str = Query("", alias="to", max_length=20),
) -> Response:
    """Requests by client and by assignee."""
    project = await conversation_reports.find_project_for(db, project.key, user, request)
    report, error, field = None, "", ""
    try:
        report = await conversation_reports.request_report(db, project, user, _day(first, "from"), _day(last, "to"))
    except ValidationError as exc:
        error, field = exc.message, exc.field or "to"
    return render(
        request,
        "pages/conversations/request_report.html",
        {
            **nav(user, project),
            "report_url": request_report_url(project.key),
            "inbox_url": requests_url(project.key),
            "report": report,
            "period": {"from": first, "to": last} if report is None else {"from": report.from_, "to": report.to},
            "error": error,
            "error_field": field,
            "chart": _chart(report) if report is not None else None,
            "hours": hours_label,
        },
        status_code=422 if error else 200,
    )


def _chart(report: ConversationRequestReport) -> dict[str, Any] | None:
    """How the requests of the period ended, by client; None when bars would say no more than the table."""
    rows = [row for row in report.clients if row.answered or row.linked or row.dismissed]
    if len(rows) < 2:
        return None
    return {
        "kind": "requests",
        "locale": get_locale(),
        "labels": [row.client.name if row.client else _("No client") for row in rows],
        "series": [
            {"name": _("Answered"), "values": [row.answered for row in rows]},
            {"name": _("Issue linked"), "values": [row.linked for row in rows]},
            {"name": _("No reply needed"), "values": [row.dismissed for row in rows]},
        ],
    }


@router.get("/projects/{project_key}/reports/client-activity/", response_class=HTMLResponse)
async def client_activity(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
    days: str = Query("", max_length=4),
) -> Response:
    """Issues against conversations, by client; the clients nobody talked to first."""
    project = await conversation_reports.find_project_for(db, project.key, user, request)
    window = int(days) if days.isascii() and days.isdigit() else 0
    if not 1 <= window <= conversation_reports.MAX_ACTIVITY_DAYS:
        window = conversation_reports.DEFAULT_ACTIVITY_DAYS
    report = await conversation_reports.client_activity(db, project, user, window)
    return render(
        request,
        "pages/conversations/client_activity.html",
        {
            **nav(user, project),
            "report_url": client_activity_url(project.key),
            "report": report,
            "windows": sorted({*WINDOWS, window}),
        },
    )
