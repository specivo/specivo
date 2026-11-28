"""Web pages for a project's agent sessions: the list, one session, and its tool-call timeline.

The list is open to everyone who can read the project; sessions tied to an
issue the reader cannot see are left out. A session's detail and its timeline
need ``manage_project`` in the project (or an administrator): the timeline is
built from the security audit log, whose rows can name issues and wiki pages
across the account's work. Only metadata is shown: the tool, the event type
and the ids and keys the audit row holds, never tool arguments or results.

The timeline is its own template (``pages/agent_sessions/_timeline.html``) and
its own route (``.../timeline/``), so other pages can embed it.

A session whose reporter sent work activity (``agent_work_activities``) also
shows "On the agent's machine", the section of the issue Agents tab
(``pages/issues/_agent_activity.html``), over all of the session's activity in
the project, with a split by issue when it spans several. Only the rows whose
anchor usage entries the reader may read count
(``AgentTimelineService.activity_for_session``).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import DEFAULT_PAGE_LIMIT
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import format_duration, get_locale
from specivo.core.utils import utcnow
from specivo.models.agent_session import AgentSession
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.agent_session_service import (
    CLIENT_KIND_API,
    PROJECT_FREE_TOOLS,
    AgentSessionService,
    ApiClientWindow,
)
from specivo.services.agent_session_usage import SessionUsage, session_entries, usage_by_session
from specivo.services.agent_time_service import AgentTimeService, AgentTotals, SessionAgentTime
from specivo.services.agent_timeline_service import AgentTimelineService
from specivo.services.agent_work_summary import BlockActivity, VisibleActivity
from specivo.services.permission_service import Permission, check_permission
from specivo.services.security_audit_service import SecurityAuditService
from specivo.web.deps import PERMISSION_DENIED, ProjectForReader, WebUser, get_templates
from specivo.web.pages.agent_activity_view import activity_view
from specivo.web.pages.ai_issue_usage import AGENT_TIME_GUIDE_URL
from specivo.web.pagination import Paging, clamp_to_last, paging_from_text

router = APIRouter(tags=["web-agent-sessions"], include_in_schema=False)

_sessions = AgentSessionService()
_audit = SecurityAuditService()
_timeline = AgentTimelineService()
_agent_time = AgentTimeService()

#: Reported work further than this outside a session row's window is called out in the header.
CONNECTION_SLACK = timedelta(minutes=2)

#: Page sizes of a session page's sections (tool calls, AI usage); the first is the default.
SECTION_PAGE_SIZES = (20, 50, 100)
#: Tool calls per page of the timeline, unless the reader picks another size.
TIMELINE_PAGE_SIZE = SECTION_PAGE_SIZES[0]
#: A section shows its pager only with more items than this.
SECTION_PAGER_MIN = 20
_PAGE_SIZES = (10, 25, 50)
#: Detail keys every MCP audit row carries; the timeline shows the others.
_COMMON_DETAILS = frozenset({"tool", "source"})
_DETAIL_VALUE_MAX = 80


def _base_url(project: Project) -> str:
    return f"/projects/{project.key}/agent-sessions/"


def _parse_active(value: str | None) -> bool | None:
    if value == "1":
        return True
    if value == "0":
        return False
    return None


def _client_label(agent_session: AgentSession) -> str:
    if not agent_session.client_name:
        return ""
    if agent_session.client_version:
        return f"{agent_session.client_name} {agent_session.client_version}"
    return agent_session.client_name


def _spend_label(usage: SessionUsage | None) -> str:
    if usage is None or not usage.spend:
        return ""
    locale = get_locale()
    return ", ".join(money.format(locale) for money in usage.spend)


async def _users(db: AsyncSession, user_ids: set[int]) -> dict[int, User]:
    if not user_ids:
        return {}
    rows = await db.execute(select(User).where(User.id.in_(user_ids)))
    return {u.id: u for u in rows.scalars().all()}


async def _issues(db: AsyncSession, issue_ids: set[int]) -> dict[int, tuple[str, str]]:
    """``{issue id: (display key, subject)}``; the sessions passed the visibility check already."""
    if not issue_ids:
        return {}
    rows = await db.execute(
        select(Issue.id, Issue.project_key, Issue.sequence_number, Issue.subject).where(Issue.id.in_(issue_ids))
    )
    return {iid: (f"{key}-{number}", subject) for iid, key, number, subject in rows.all()}


def measured_cell(totals: AgentTotals | None) -> dict[str, Any] | None:
    """Measured wall clock and agent time of *totals* as a table cell shows them; ``None`` when nothing is measured."""
    if totals is None or not totals.measured:
        return None
    return {
        "wall": format_duration(totals.wall_seconds),
        "sum": format_duration(totals.active_seconds),
        "wall_seconds": totals.wall_seconds,
        "active_seconds": totals.active_seconds,
        "partly": totals.partly_measured,
    }


def activity_context(
    activity: BlockActivity | None,
    labels: dict[int, tuple[str, str]],
    agent_time: SessionAgentTime | None = None,
) -> dict[str, Any] | None:
    """The session's "On the agent's machine" view (``pages/issues/_agent_activity.html``); ``None`` without any.

    *labels* from ``AgentTimelineService.session_issue_labels``. With *agent_time*, the "By
    issue" table also shows each issue's measured time.
    """
    if activity is None:
        return None
    measured: dict[int | None, dict[str, Any]] = {}
    if agent_time is not None:
        measured = {issue_id: cell for issue_id, t in agent_time.by_issue.items() if (cell := measured_cell(t))}
    return activity_view(activity, get_locale(), labels, measured)


def _work_window(
    agent_time: SessionAgentTime, activity: BlockActivity | None, visible: VisibleActivity | None
) -> tuple[datetime | None, datetime | None]:
    """The first and last instant of the session's reported work: measured spans and the activity timeline.

    The timeline is not split by issue, so it is used only when none of the
    activity is on an issue the reader cannot see.
    """
    starts = [t for t in (agent_time.first_active_at,) if t is not None]
    ends = [t for t in (agent_time.last_active_at,) if t is not None]
    if activity is not None and activity.timeline and visible is not None and not visible.hidden:
        starts.append(activity.timeline[0].start)
        ends.append(max(segment.end for segment in activity.timeline))
    return (min(starts) if starts else None, max(ends) if ends else None)


def connection_view(
    agent_session: AgentSession,
    agent_time: SessionAgentTime,
    activity: BlockActivity | None,
    visible: VisibleActivity | None,
) -> dict[str, Any]:
    """What the header says about its times: they are the connection's, and whether the work ran beyond them.

    The reported work (measured spans, activity timeline) belongs to the client
    session, matched by its client session id, so a client that reconnected
    (a new session row with the same id) reports work outside this row's
    window. More than :data:`CONNECTION_SLACK` before ``started_at`` or after
    the last activity (or the end) is called out.
    """
    first, last = _work_window(agent_time, activity, visible)
    window_end = max(agent_session.ended_at or agent_session.last_activity_at, agent_session.last_activity_at)
    beyond = bool(
        (first is not None and first < agent_session.started_at - CONNECTION_SLACK)
        or (last is not None and last > window_end + CONNECTION_SLACK)
    )
    return {
        "beyond": beyond,
        "by_client_id": bool(agent_session.external_session_id),
        "work_start": first,
        "work_end": last,
    }


def agent_time_view(agent_time: SessionAgentTime, visible: VisibleActivity | None) -> dict[str, Any] | None:
    """The session's measured agent time as the page shows it; ``None`` when nothing measured is visible.

    ``tool`` is the time in tool runs the reporter sent (the chips), on the
    issues measured time counts; ``outside`` the measured agent time not
    covered by them (mostly the model's thinking and writing). ``outside`` is
    a rough figure: tool runs in parallel each count their time, so it is
    shown only when the activity is complete, every entry is measured and the
    difference is not negative.
    """
    if not agent_time.measured:
        return None
    total = agent_time.total
    show_tool = visible is not None and visible.runs > 0
    tool_seconds = visible.tool_seconds if visible is not None else 0
    outside = total.active_seconds - tool_seconds
    rough_ok = visible is not None and not visible.truncated and not total.partly_measured and outside >= 0
    return {
        "wall": format_duration(total.wall_seconds),
        "sum": format_duration(total.active_seconds),
        "wall_seconds": total.wall_seconds,
        "active_seconds": total.active_seconds,
        "tool": format_duration(tool_seconds) if show_tool else "",
        "tool_seconds": tool_seconds if show_tool else None,
        "outside": format_duration(outside) if show_tool and rough_ok else "",
        "partly": total.partly_measured,
        "unmeasured_entries": total.unmeasured_entries,
        "versions": list(total.versions),
        "several_versions": len(total.versions) > 1,
        "partial_view": agent_time.partial_view,
    }


async def _session_rows(
    db: AsyncSession, viewer: User, project: Project, sessions: list[AgentSession]
) -> list[dict[str, Any]]:
    """The sessions as the list and the detail header show them; a parent hidden from *viewer* is left out."""
    hidden = await _sessions.hidden_parents(db, project.id, viewer, sessions)
    users = await _users(db, {s.user_id for s in sessions})
    issues = await _issues(db, {s.issue_id for s in sessions if s.issue_id is not None})
    usage = await usage_by_session(db, viewer, [s.id for s in sessions])
    now = utcnow()
    rows = []
    for s in sessions:
        account = users.get(s.user_id)
        issue = issues.get(s.issue_id) if s.issue_id is not None else None
        session_usage = usage.get(s.id)
        parent_shown = s.id not in hidden
        rows.append(
            {
                "id": s.id,
                "account_login": account.login if account else "",
                "account_name": (account.display_name or account.login) if account else "",
                "service_account": bool(account and account.is_service_account),
                "client": _client_label(s),
                "client_type": s.client_type or "",
                "issue_key": issue[0] if issue else "",
                "issue_subject": issue[1] if issue else "",
                "external_session_id": s.external_session_id or "",
                "parent_external_session_id": (s.parent_external_session_id or "") if parent_shown else "",
                "parent_session_id": s.parent_session_id if parent_shown else None,
                "started_at": s.started_at,
                "last_activity_at": s.last_activity_at,
                "ended_at": s.ended_at,
                "active": _sessions.is_active(s, now),
                "tool_calls": s.tool_call_count,
                "usage_entries": session_usage.entries if session_usage else 0,
                "spend": _spend_label(session_usage),
            }
        )
    return rows


async def _can_manage(db: AsyncSession, user: User, project: Project, request: Request | None = None) -> bool:
    return await check_permission(user, project.id, Permission.MANAGE_PROJECT, db, request=request)


async def _managed_session(
    request: Request, db: AsyncSession, user: User, project: Project, session_id: int
) -> AgentSession:
    """Session *session_id* of *project* for a reader with ``manage_project``: 403 (audited) without it, else 404."""
    if not await _can_manage(db, user, project, request):
        raise HTTPException(status_code=403, detail=PERMISSION_DENIED)
    try:
        return await _sessions.get_for_project(db, project.id, session_id, user)
    except NotFoundError:
        raise HTTPException(status_code=404, detail="Agent session not found") from None


def _detail_items(details: dict[str, Any]) -> list[tuple[str, str]]:
    """The ids and keys of an audit row's details, minus the ones every row has, cut for display."""
    items = []
    for key, value in details.items():
        if key in _COMMON_DETAILS or value is None or value == "" or value == [] or value == {}:
            continue
        text = ", ".join(str(v) for v in value) if isinstance(value, list) else str(value)
        if len(text) > _DETAIL_VALUE_MAX:
            text = text[: _DETAIL_VALUE_MAX - 1] + "…"
        items.append((key, text))
    return items


def section_paging(page: str = "", per_page: str = "") -> Paging:
    """A section's page from the query text: page 1 and the first of ``SECTION_PAGE_SIZES`` unless valid."""
    return paging_from_text(page, per_page, default=SECTION_PAGE_SIZES[0], sizes=SECTION_PAGE_SIZES)


def _pager(total: int, paging: Paging, page_url: str, partial_url: str, prefix: str) -> dict[str, Any]:
    """What ``pages/agent_sessions/_pager.html`` renders for one section."""
    return {
        "total": total,
        "paging": paging,
        "page_url": page_url,
        "partial_url": partial_url,
        "prefix": prefix,
        "min": SECTION_PAGER_MIN,
    }


async def timeline_context(
    db: AsyncSession, project: Project, agent_session: AgentSession, paging: Paging | None = None
) -> dict[str, Any]:
    """The context ``pages/agent_sessions/_timeline.html`` renders: one page of the session's tool calls.

    Rows of this project and the project-less rows of ``PROJECT_FREE_TOOLS``
    (the others can name other projects' issues); newest first, at most
    *paging* (sizes ``SECTION_PAGE_SIZES``, default ``TIMELINE_PAGE_SIZE``)
    per page. Embedding pages pass the result as ``timeline`` and include the
    template.
    """
    paging = paging or section_paging()

    async def load(p: Paging) -> tuple[list[Any], int]:
        return await _audit.list_events(
            db,
            agent_session_id=agent_session.id,
            project_id=project.id,
            projectless_tools=PROJECT_FREE_TOOLS,
            offset=p.offset,
            limit=p.limit,
        )

    items, total = await load(paging)
    if paging.past_end(total):
        # A page past the end (rows went away, or a hand-edited URL): show the last one.
        paging = clamp_to_last(paging, total)
        items, total = await load(paging)
    _logins, keys = await _audit.names_for(db, items)
    return {
        "rows": [
            {
                "created_at": item.created_at,
                "event_type": item.event_type,
                "tool": str(item.details.get("tool") or ""),
                "details": _detail_items(item.details),
                "project_key": keys.get(item.project_id, "") if item.project_id is not None else "",
            }
            for item in items
        ],
        "total": total,
        "pager": _pager(
            total,
            paging,
            f"{_base_url(project)}{agent_session.id}/",
            f"{_base_url(project)}{agent_session.id}/timeline/",
            "",
        ),
    }


async def usage_context(
    db: AsyncSession,
    user: User,
    project: Project,
    agent_session: AgentSession,
    paging: Paging | None = None,
) -> dict[str, Any]:
    """The context ``pages/agent_sessions/_usage.html`` renders: one page of the session's AI usage entries."""
    from specivo.services.ai_usage_service import AiUsageService
    from specivo.web.pages.ai_usage.rows import _rows

    paging = paging or section_paging()
    entries, total = await session_entries(db, user, agent_session, offset=paging.offset, limit=paging.limit)
    if paging.past_end(total):
        paging = clamp_to_last(paging, total)
        entries, total = await session_entries(db, user, agent_session, offset=paging.offset, limit=paging.limit)
    refs = await AiUsageService().references(db, user, entries)
    page_url = f"{_base_url(project)}{agent_session.id}/"
    return {
        "rows": await _rows(db, user, entries, refs),
        "return_to": page_url,
        "pager": _pager(total, paging, page_url, f"{page_url}usage/", "usage_"),
    }


@router.get("/projects/{project_key}/agent-sessions/", response_class=HTMLResponse)
async def agent_session_list(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    account: str = "",
    issue: str = "",
    active: str = "",
    kind: str = "",
    page: str = "",
    per_page: str = "",
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The project's agent sessions, most recently active first, with filters and pagination.

    ``kind=api`` lists the project's API client windows instead (REST key use
    with no agent identity), for readers with ``manage_project``; others get
    an empty list.
    """
    paging = paging_from_text(page, per_page, default=DEFAULT_PAGE_LIMIT, sizes=_PAGE_SIZES)
    account, issue = account.strip()[:100], issue.strip()[:50]
    active_value = _parse_active(active)
    api_kind = kind == CLIENT_KIND_API
    can_inspect = await _can_manage(db, user, project)
    sessions: list[AgentSession] = []
    api_rows: list[dict[str, Any]] = []
    total = 0
    filters = None
    if not api_kind or can_inspect:
        filters = await _sessions.filters_for(
            db, project.id, user, account=account or None, issue_ref=issue or None, active=active_value
        )
    if filters is not None and not api_kind:
        sessions, total = await _sessions.list_for_project(
            db, project.id, user, filters, offset=paging.offset, limit=paging.limit
        )
    elif filters is not None and can_inspect:
        windows, total = await _sessions.list_api_clients(
            db, project.id, filters, offset=paging.offset, limit=paging.limit
        )
        api_rows = [_api_client_row(w) for w in windows]
    query = {
        k: v
        for k, v in (
            ("account", account),
            ("issue", issue),
            ("active", active if active_value is not None else ""),
            ("kind", CLIENT_KIND_API if api_kind else ""),
        )
        if v
    }
    return get_templates().TemplateResponse(
        request,
        "pages/projects/agent_sessions.html",
        context={
            "user": user,
            "active_page": "agent_sessions",
            "active_project": project,
            "project": project,
            "rows": await _session_rows(db, user, project, sessions),
            "api_rows": api_rows,
            "api_kind": api_kind,
            "total": total,
            "paging": paging,
            "filters": {
                "account": account,
                "issue": issue,
                "active": active if active_value is not None else "",
                "kind": CLIENT_KIND_API if api_kind else "",
            },
            "page_query": urlencode(query),
            "can_inspect": can_inspect,
        },
    )


def _api_client_row(window: ApiClientWindow) -> dict[str, Any]:
    """An API client window as the list shows it: account, key, client, calls, first and last use."""
    s = window.session
    return {
        "id": s.id,
        "account_login": window.account_login,
        "account_name": window.account_name,
        "service_account": window.is_service_account,
        "api_key_name": window.api_key_name or "",
        "client": _client_label(s),
        "tool_calls": window.calls,
        "started_at": window.first_use,
        "last_activity_at": window.last_use,
        "ended_at": s.ended_at,
        "active": window.active(),
    }


@router.get("/projects/{project_key}/agent-sessions/{session_id}/", response_class=HTMLResponse)
async def agent_session_detail(
    request: Request,
    session_id: int,
    user: WebUser,
    project: ProjectForReader,
    page: str = "",
    per_page: str = "",
    usage_page: str = "",
    usage_per_page: str = "",
    db: AsyncSession = DB_SESSION,
) -> Response:
    """One session: who and what ran it, its tool calls, its work on the agent's machine, its AI usage.

    Needs manage_project.

    ``page``/``per_page`` page the tool calls, ``usage_page``/``usage_per_page`` the AI usage; each
    section also loads its pages in place (``.../timeline/``, ``.../usage/``).
    """
    agent_session = await _managed_session(request, db, user, project, session_id)
    [row] = await _session_rows(db, user, project, [agent_session])
    lineage = await _sessions.visible_lineage(db, project.id, agent_session, user)
    agent_time = await _agent_time.for_session(db, user, project, agent_session)
    activity = await _timeline.activity_for_session(db, user, project, agent_session)
    labels = await _timeline.session_issue_labels(db, user, activity, agent_time.by_issue)
    visible = VisibleActivity.of(activity, labels)
    await _audit.log_resource_viewed(
        db,
        user_id=user.id,
        resource="agent_session",
        resource_key=str(agent_session.id),
        resource_id=agent_session.id,
        project_id=project.id,
        request=request,
    )
    return get_templates().TemplateResponse(
        request,
        "pages/projects/agent_session_detail.html",
        context={
            "user": user,
            "active_page": "agent_sessions",
            "active_project": project,
            "project": project,
            "session": row,
            "lineage": [
                {
                    "id": s.id,
                    "external_session_id": s.external_session_id or "",
                    "client": _client_label(s),
                    "started_at": s.started_at,
                    "is_parent": s.id == agent_session.parent_session_id,
                }
                for s in lineage
            ],
            "timeline": await timeline_context(db, project, agent_session, section_paging(page, per_page)),
            "usage": await usage_context(db, user, project, agent_session, section_paging(usage_page, usage_per_page)),
            "activity": activity_context(activity, labels, agent_time),
            "agent_time": agent_time_view(agent_time, visible),
            "connection": connection_view(agent_session, agent_time, activity, visible),
            "agent_time_guide_url": AGENT_TIME_GUIDE_URL,
        },
    )


@router.get("/projects/{project_key}/agent-sessions/{session_id}/timeline/", response_class=HTMLResponse)
async def agent_session_timeline(
    request: Request,
    session_id: int,
    user: WebUser,
    project: ProjectForReader,
    page: str = "",
    per_page: str = "",
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The session's tool-call timeline alone, for pages that embed it (htmx). Needs manage_project."""
    agent_session = await _managed_session(request, db, user, project, session_id)
    return get_templates().TemplateResponse(
        request,
        "pages/agent_sessions/_timeline.html",
        context={
            "user": user,
            "timeline": await timeline_context(db, project, agent_session, section_paging(page, per_page)),
        },
    )


@router.get("/projects/{project_key}/agent-sessions/{session_id}/usage/", response_class=HTMLResponse)
async def agent_session_usage(
    request: Request,
    session_id: int,
    user: WebUser,
    project: ProjectForReader,
    page: str = "",
    per_page: str = "",
    db: AsyncSession = DB_SESSION,
) -> Response:
    """One page of the session's AI usage alone, for the session page's in-place paging. Needs manage_project."""
    agent_session = await _managed_session(request, db, user, project, session_id)
    return get_templates().TemplateResponse(
        request,
        "pages/agent_sessions/_usage.html",
        context={
            "user": user,
            "usage": await usage_context(db, user, project, agent_session, section_paging(page, per_page)),
        },
    )
