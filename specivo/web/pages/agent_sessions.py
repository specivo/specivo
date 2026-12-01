"""Web pages for a project's agent sessions: the list, one session, its steps and its AI usage.

The listed unit is a row of the agent sessions read model
(``agent_work_sessions``): a client session's main thread (a parent), one of
its subagents (a child) or a connection window whose client session is
unknown ("connection only"). The list pages over parents and shows their
children under them; ids in URLs are read model ids. Old links that hold a
connection window id go through ``.../agent-sessions/by-connection/{id}/``.

Who sees what (``specivo.services.agent_work_session_reads``): a session is
the project's for a reader when it has a link in the project to an issue the
reader may see (or a project-level link). Links, steps, times and activity of
issues the reader cannot see are left out, with nothing that says they exist.
Measured time, usage and work activity follow the AI usage rules on top.

The list is open to every reader of the project; a session's page, its steps
and its usage need ``manage_project`` (or an administrator): the steps come
from the security audit log, whose rows name issues and pages across the
account's work. Only metadata is shown, never tool arguments or results.

The steps timeline (``pages/agent_sessions/_timeline.html``, route
``.../timeline/``) and the usage table (``.../usage/``) are their own
templates and routes, so other pages embed them.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Any
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.app_url import prefixed
from specivo.core.constants import DEFAULT_PAGE_LIMIT
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import format_duration, get_locale
from specivo.core.utils import utcnow
from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_session import (
    IDENTITY_CONNECTION,
    IDENTITY_DECLARED,
    IDENTITY_REPORTER,
    ROLE_WORKED,
    THREAD_SUBAGENT,
    AgentWorkSession,
)
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services import agent_work_session_reads as reads
from specivo.services.agent_session_figures import figures_for
from specivo.services.agent_session_service import (
    CLIENT_KIND_API,
    PROJECT_FREE_TOOLS,
    AgentSessionService,
    ApiClientWindow,
)
from specivo.services.agent_session_steps import (
    FILTER_ALL,
    FILTER_MAIN,
    FILTER_UNASSIGNED,
    StepSource,
    StepsPage,
    session_step_source,
    step_source,
    steps_page,
)
from specivo.services.agent_session_usage import SessionUsage, session_entries
from specivo.services.agent_step_attribution import STEP_READ_LIMIT
from specivo.services.agent_thread_usage import ThreadUsage, thread_usage
from specivo.services.agent_time_service import AgentTimeService, AgentTotals, SessionAgentTime
from specivo.services.agent_timeline_service import AgentTimelineService
from specivo.services.agent_work_session_backfill import read_model_rebuilding
from specivo.services.agent_work_summary import BlockActivity, VisibleActivity
from specivo.services.permission_service import Permission, check_permission
from specivo.services.security_audit_service import SecurityAuditService, project_rows_clause
from specivo.web.deps import PERMISSION_DENIED, ProjectForReader, WebUser, get_templates
from specivo.web.pages.agent_activity_view import ActivityNav, ActivityState, activity_view, paged_activity
from specivo.web.pages.agent_session_sections import (
    SECTION_PAGE_SIZES,
    SectionQuery,
    SessionIssue,
    issue_filter,
    join_query,
    page_of,
    pager,
    push_url,
    section_paging,
    suggestions,
)
from specivo.web.pages.ai_issue_usage import AGENT_TIME_GUIDE_URL
from specivo.web.pages.ai_spend_reports.view import _short_int
from specivo.web.pagination import Paging, clamp_to_last, paging_from_text

router = APIRouter(tags=["web-agent-sessions"], include_in_schema=False)

_sessions = AgentSessionService()
_audit = SecurityAuditService()
_timeline = AgentTimelineService()
_agent_time = AgentTimeService()

#: Where the hint about subagents and measured time points to.
REPORTER_GUIDE_URL = "https://specivo.io/docs/specivo/ai-agents/reporting-ai-usage/"

#: Reported work further than this outside a session's connections is called out in the header.
CONNECTION_SLACK = timedelta(minutes=2)

#: Tool calls per page of the timeline, unless the reader picks another size.
TIMELINE_PAGE_SIZE = SECTION_PAGE_SIZES[0]
_PAGE_SIZES = (10, 25, 50)
#: Issue chips shown on a list row before "+N".
ISSUE_CHIPS = 3
#: Children of a parent shown before "Show N more subagents" (desktop; the phone layout shows three).
CHILDREN_SHOWN = 5
#: Detail keys every MCP audit row carries; the timeline shows the others.
_COMMON_DETAILS = frozenset({"tool", "source"})
_DETAIL_VALUE_MAX = 80
#: A thread id is shown by its first characters only.
_THREAD_SHORT = 8


def _base_url(project: Project) -> str:
    return f"/projects/{project.key}/agent-sessions/"


def _parse_active(value: str | None) -> bool | None:
    if value == "1":
        return True
    if value == "0":
        return False
    return None


def _client_label(item: AgentSession | AgentWorkSession) -> str:
    if not item.client_name:
        return ""
    if item.client_version:
        return f"{item.client_name} {item.client_version}"
    return item.client_name


def _spend_label(usage: SessionUsage | None) -> str:
    if usage is None or not usage.spend:
        return ""
    locale = get_locale()
    return ", ".join(money.format(locale) for money in usage.spend)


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


def _work_cell(work: reads.ThreadWork | None) -> dict[str, Any] | None:
    """Tool runs, files changed and tests of some work activity; ``None`` without any."""
    if work is None or not work.rows:
        return None
    return {
        "runs": work.runs,
        "files": work.files_changed,
        "tests": work.test_runs,
        "tests_failed": work.test_runs_failed,
        "truncated": work.truncated,
    }


def _about(work: reads.ThreadWork | None) -> dict[str, Any] | None:
    """A thread's time: exact when the reporter measured it on every row (``exact``), else "about" (the length
    of its reported active spans); ``None`` without either."""
    if work is None:
        return None
    if work.active_seconds is not None:
        return {"text": format_duration(work.active_seconds), "seconds": work.active_seconds, "exact": True}
    if not work.span_seconds:
        return None
    return {"text": format_duration(work.span_seconds), "seconds": work.span_seconds, "exact": False}


def _breakdown_cell(part: ThreadUsage | None) -> dict[str, Any] | None:
    """A subagent's tokens and cost, its breakdown of the session's usage; ``None`` when it reported none."""
    if part is None:
        return None
    locale = get_locale()
    return {
        "tokens": part.tokens,
        "tokens_short": _short_int(part.tokens, locale),
        "spend": ", ".join(m.format(locale) for m in part.spend),
        "api_equivalent": ", ".join(m.format(locale) for m in part.api_equivalent),
        "models": part.models,
    }


def _short_thread(thread: str | None) -> str:
    return (thread or "")[:_THREAD_SHORT]


def _basis(row: AgentWorkSession, matches: tuple[str, ...] | list[str]) -> str:
    """The basis badge of a parent: ``connection`` (connection only), ``declared`` (waiting), ``reporter``
    (reporter only, no connection matched), or ``""`` when reporter data and a connection both exist."""
    if row.identity == IDENTITY_CONNECTION:
        return "connection"
    if row.identity == IDENTITY_DECLARED:
        return "declared"
    if row.identity == IDENTITY_REPORTER and not matches:
        return "reporter"
    return ""


def _issue_chips(links: list[reads.LinkView]) -> dict[str, Any]:
    chips = [{"key": link.issue_key, "subject": link.subject} for link in links if link.issue_key]
    return {"shown": chips[:ISSUE_CHIPS], "more": max(len(chips) - ISSUE_CHIPS, 0), "all": chips}


def _own_client(own: reads.OwnFields) -> str:
    """The client label of :func:`reads.own_fields` (empty for a stub)."""
    if not own.client_name:
        return own.tool_slug or ""
    return f"{own.client_name} {own.client_version}" if own.client_version else own.client_name


def _member_label(row: AgentWorkSession, *, stub: bool = False) -> dict[str, str]:
    """How a non-root row names itself: a subagent by its type or short thread id, a child session by its client.

    A *stub* (no visible link of its own) names nothing of its own.
    """
    own = reads.own_fields(row, stub=stub)
    if row.thread_kind == THREAD_SUBAGENT:
        return {"kind": "subagent", "agent_type": own.agent_type or "", "thread": _short_thread(own.thread)}
    return {"kind": "session", "agent_type": "", "thread": "", "client": _own_client(own)}


async def _can_manage(db: AsyncSession, user: User, project: Project, request: Request | None = None) -> bool:
    return await check_permission(user, project.id, Permission.MANAGE_PROJECT, db, request=request)


# ---------------------------------------------------------------------------
# The list
# ---------------------------------------------------------------------------


async def _tree_rows(
    db: AsyncSession, viewer: User, project: Project, page: reads.TreePage, *, can_inspect: bool, filtered: bool
) -> list[dict[str, Any]]:
    """The trees of *page* as the list renders them: one parent dict each, with its children.

    Time, usage and work come from ``agent_session_figures`` (the REST and MCP lists' figures): none for a stub.
    """
    figures = await figures_for(db, viewer, project, [m for tree in page.trees for m in tree.members])
    now = utcnow()
    base = _base_url(project)
    rows = []
    for tree in page.trees:
        root = tree.root.row
        session_usage = figures.usage_of(tree.root)
        children = []
        for member in tree.children:
            is_session = member.row.thread_kind != THREAD_SUBAGENT
            work = figures.work_of(member)
            children.append(
                {
                    "id": member.id,
                    # Nested subagents are indented under the thread that started them, at most three levels.
                    "depth": min(member.depth, 3),
                    "url": f"{base}{member.id}/" if can_inspect else "",
                    **_member_label(member.row, stub=not member.links),
                    "state": member.state(now),
                    "issues": _issue_chips(member.issue_links()),
                    "started_at": member.started_at,
                    "last_activity_at": member.last_activity_at,
                    "about": None if is_session else _about(work),
                    "measured": measured_cell(figures.measured_of(member)) if is_session else None,
                    "breakdown": None if is_session else _breakdown_cell(figures.usage_breakdown_of(member)),
                    "work": _work_cell(work),
                    "steps": member.step_count,
                    "steps_counted": bool(member.links) and member.steps_shown,
                    "steps_truncated": bool(member.links) and member.steps_shown and member.row.steps_truncated,
                    "matched": member.matched,
                }
            )
        matched = [c for c in children if c["matched"]]
        rows.append(
            {
                "id": root.id,
                "url": f"{base}{root.id}/" if can_inspect else "",
                "account_login": tree.account.login,
                "account_name": tree.account.display_name,
                "service_account": tree.account.is_service_account,
                "client": "" if tree.stub else _client_label(root),
                "tool": reads.own_fields(root, stub=tree.stub).tool_slug or "",
                "client_type": "" if tree.stub else (tree.client_type or ""),
                "external_session_id": "" if tree.stub else (root.external_session_id or ""),
                "state": tree.state(now),
                # A stub's identity is its own: no basis badge.
                "basis": "" if tree.stub else _basis(root, tree.matches),
                "stub": tree.stub,
                "issues": _issue_chips(tree.issue_links()),
                "started_at": tree.started_at,
                "last_activity_at": tree.last_activity_at,
                "measured": measured_cell(figures.measured_of(tree.root)),
                "work": _work_cell(figures.work_of(tree.root)),
                "steps": tree.step_count,
                "steps_counted": not tree.stub and root.steps_basis != "none",
                "steps_truncated": not tree.stub and root.steps_truncated,
                "usage_entries": session_usage.entries if session_usage else 0,
                "spend": _spend_label(session_usage),
                "children": children,
                "child_total": tree.child_total,
                "children_beyond": max(tree.child_total - len(children), 0),
                "more_desktop": max(len(children) - CHILDREN_SHOWN, 0),
                "more_mobile": max(len(children) - 3, 0),
                "issue_filter": filtered,
                "matched_count": len(matched),
                "others_count": len(children) - len(matched),
            }
        )
    return rows


@dataclass
class ListQuery:
    """The list's query string: filters and the page (``session`` has the alias ``external_session_id``)."""

    account: str = ""
    issue: str = ""
    active: str = ""
    kind: str = ""
    session: str = ""
    external_session_id: str = ""
    page: str = ""
    per_page: str = ""

    def __post_init__(self) -> None:
        self.account, self.issue = self.account.strip()[:100], self.issue.strip()[:50]
        self.session = (self.session or self.external_session_id).strip()[:200]
        if _parse_active(self.active) is None:
            self.active = ""
        self.kind = CLIENT_KIND_API if self.kind == CLIENT_KIND_API else ""

    @property
    def active_value(self) -> bool | None:
        return _parse_active(self.active)

    def filters(self) -> dict[str, str]:
        return {
            "account": self.account,
            "issue": self.issue,
            "active": self.active,
            "kind": self.kind,
            "session": self.session,
        }


async def _api_rows(
    db: AsyncSession, user: User, project: Project, q: ListQuery, paging: Paging, can_inspect: bool
) -> tuple[list[dict[str, Any]], int]:
    """The project's API client windows for a manager; nothing for anyone else or with an issue or session filter."""
    if not can_inspect or q.issue or q.session:
        return [], 0
    filters = await _sessions.filters_for(db, project.id, user, account=q.account or None, active=q.active_value)
    if filters is None:
        return [], 0
    windows, total = await _sessions.list_api_clients(db, project.id, filters, offset=paging.offset, limit=paging.limit)
    return [_api_client_row(w) for w in windows], total


@router.get("/projects/{project_key}/agent-sessions/", response_class=HTMLResponse)
async def agent_session_list(
    request: Request,
    user: WebUser,
    project: ProjectForReader,
    q: Annotated[ListQuery, Depends()],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The project's agent sessions: parents most recently active first, each with its subagents.

    Filters: ``account`` (login), ``issue`` (key: trees with a member that
    worked on it), ``active``, ``session`` (client session id; alias
    ``external_session_id``). ``kind=api`` lists the project's API client
    windows instead (REST key use with no agent identity), for readers with
    ``manage_project``; others get an empty list.
    """
    paging = paging_from_text(q.page, q.per_page, default=DEFAULT_PAGE_LIMIT, sizes=_PAGE_SIZES)
    api_kind = q.kind == CLIENT_KIND_API
    can_inspect = await _can_manage(db, user, project)
    api_rows: list[dict[str, Any]] = []
    rows: list[dict[str, Any]] = []
    total = subagent_total = 0
    has_reporter = True
    if api_kind:
        api_rows, total = await _api_rows(db, user, project, q, paging, can_inspect)
    else:
        tree_filters = await reads.filters_for(
            db,
            project,
            user,
            account=q.account or None,
            issue_ref=q.issue or None,
            active=q.active_value,
            external_session_id=q.session or None,
        )
        if tree_filters is not None:
            tree_page = await reads.list_for_project(
                db, project, user, tree_filters, offset=paging.offset, limit=paging.limit
            )
            total, subagent_total, has_reporter = tree_page.total, tree_page.subagent_total, tree_page.has_reporter
            rows = await _tree_rows(
                db, user, project, tree_page, can_inspect=can_inspect, filtered=tree_filters.issue_id is not None
            )
    query = {k: v for k, v in q.filters().items() if v}
    return get_templates().TemplateResponse(
        request,
        "pages/projects/agent_sessions.html",
        context={
            "user": user,
            "active_page": "agent_sessions",
            "active_project": project,
            "project": project,
            "rows": rows,
            "api_rows": api_rows,
            "api_kind": api_kind,
            "total": total,
            "subagent_total": subagent_total,
            "paging": paging,
            "filters": q.filters(),
            "page_query": urlencode(query),
            "can_inspect": can_inspect,
            "show_reporter_hint": not api_kind and not has_reporter and not query,
            "rebuilding": not api_kind and await read_model_rebuilding(db),
            "reporter_guide_url": REPORTER_GUIDE_URL,
            "children_shown": CHILDREN_SHOWN,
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


# ---------------------------------------------------------------------------
# One session
# ---------------------------------------------------------------------------


async def _managed_row(
    request: Request, db: AsyncSession, user: User, project: Project, session_id: int
) -> AgentWorkSession:
    """Session *session_id* of *project* for a reader with ``manage_project``: 403 (audited) without it, else 404."""
    if not await _can_manage(db, user, project, request):
        raise HTTPException(status_code=403, detail=PERMISSION_DENIED)
    try:
        return await reads.get_for_project(db, project, session_id, user)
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


async def timeline_context(
    db: AsyncSession,
    user: User,
    project: Project,
    page_id: int,
    source: StepSource,
    paging: Paging | None = None,
    thread: str = "",
) -> dict[str, Any]:
    """The context ``pages/agent_sessions/_timeline.html`` renders: one page of a session's steps.

    Rows of this project and the project-less rows of ``PROJECT_FREE_TOOLS``
    (the others can name other projects' issues), without the rows that name
    an issue *user* cannot see; newest first, at most *paging* (sizes
    ``SECTION_PAGE_SIZES``, default ``TIMELINE_PAGE_SIZE``) per page. Each
    step is labelled with the thread it is assigned to; *thread* filters by
    it (``all``, ``main``, ``unassigned`` or a subagent's row id).
    *page_id* is the session whose page the pager links to.
    """
    paging = paging or section_paging()
    hidden = await reads.hidden_steps_clause(db, user)
    conditions = [project_rows_clause(project.id, PROJECT_FREE_TOOLS, None)]
    if hidden is not None:
        conditions.append(hidden)
    # A filter applies only where the reader can see it: with a subagent to tell apart (or a subagent's page).
    chosen = source.filter_of(thread) if len(source.threads) > 1 or source.fixed is not None else FILTER_ALL
    names: dict[str | None, dict[str, Any]] = {
        key: {"id": row.id, **_member_label(row)} for key, row in source.threads.items() if key is not None
    }

    async def load(p: Paging) -> StepsPage:
        return await steps_page(
            db,
            source.windows,
            source.client,
            conditions,
            visible=set(source.threads),
            thread_filter=chosen,
            offset=p.offset,
            limit=p.limit,
        )

    page = await load(paging)
    if paging.past_end(page.total):
        # A page past the end (rows went away, or a hand-edited URL): show the last one.
        paging = clamp_to_last(paging, page.total)
        page = await load(paging)
    _logins, keys = await _audit.names_for(db, [step.row for step in page.steps])
    page_url = f"{_base_url(project)}{page_id}/"
    filter_value = "" if chosen == FILTER_ALL or source.fixed is not None else thread
    query = urlencode({"thread": filter_value}) if filter_value else ""
    # Threads are named only when the reader sees a subagent: otherwise every step is the parent's, unlabelled.
    show_threads = page.timeline and source.fixed is None and len(source.threads) > 1
    return {
        "rows": [
            {
                "created_at": step.row.created_at,
                "event_type": step.row.event_type,
                "tool": str(step.row.details.get("tool") or ""),
                "details": _detail_items(step.row.details),
                "project_key": keys.get(step.row.project_id, "") if step.row.project_id is not None else "",
                "thread": _thread_label(names, step.thread, step.assigned, _base_url(project)),
            }
            for step in page.steps
        ],
        "total": page.total,
        "pager": pager(page.total, paging, page_url, f"{page_url}timeline/", "", query),
        "show_threads": show_threads,
        "filters": _thread_filters(names, chosen, f"{page_url}timeline/") if show_threads else [],
        "subagent": source.fixed is not None,
        "contested": page.contested if show_threads else 0,
        "no_timeline": not page.timeline and source.fixed is None and page.all_total > 0,
        # Subagents exist but sent no timeline: their steps cannot be told apart from the parent's.
        "no_timeline_subagents": len(source.threads) > 1,
        "truncated": page.truncated,
        "read_limit": STEP_READ_LIMIT,
    }


def _thread_label(
    names: dict[str | None, dict[str, Any]], thread: str | None, assigned: bool, base: str
) -> dict[str, Any]:
    """How a step's thread is named: ``main``, a subagent (its name and page) or ``unassigned``."""
    if not assigned:
        return {"kind": "unassigned"}
    item = names.get(thread)
    if thread is None or item is None:
        return {"kind": "main"}
    return {**item, "url": f"{base}{item['id']}/"}


def _thread_filters(names: dict[str | None, dict[str, Any]], chosen: str, partial_url: str) -> list[dict[str, Any]]:
    """The thread filter's choices: All, Main, each visible subagent, Unassigned."""
    options: list[dict[str, Any]] = [
        {"value": "", "kind": "all", "selected": chosen == FILTER_ALL},
        {"value": FILTER_MAIN, "kind": "main", "selected": chosen == FILTER_MAIN},
    ]
    for thread, item in names.items():
        options.append({"value": str(item["id"]), **item, "selected": chosen == thread})
    options.append({"value": FILTER_UNASSIGNED, "kind": "unassigned", "selected": chosen == FILTER_UNASSIGNED})
    return [{**option, "partial_url": partial_url} for option in options]


async def usage_context(
    db: AsyncSession,
    user: User,
    project: Project,
    page_id: int,
    main_row: AgentWorkSession,
    q: SectionQuery | None = None,
    issues: dict[str, SessionIssue] | None = None,
) -> dict[str, Any]:
    """The context ``pages/agent_sessions/_usage.html`` renders: one page of the client session's AI usage.

    *q* (``usage_page``, ``usage_per_page``, ``usage_issue``) pages it and filters it by issue; the filter
    matches only *issues* (the session's issues the reader may see): any other key lists nothing.
    """
    from specivo.services.ai_usage_service import AiUsageService
    from specivo.web.pages.ai_usage.rows import _rows

    q = q or SectionQuery("usage_", section_paging())
    known = issues or {}
    paging = q.paging
    chosen = known.get(q.issue) if q.issue else None
    entries: list[Any] = []
    total = 0
    if not q.issue or chosen is not None:
        issue_id = chosen.issue_id if chosen else None
        entries, total = await session_entries(
            db, user, main_row, offset=paging.offset, limit=paging.limit, project=project, issue_id=issue_id
        )
        if paging.past_end(total):
            paging = clamp_to_last(paging, total)
            entries, total = await session_entries(
                db, user, main_row, offset=paging.offset, limit=paging.limit, project=project, issue_id=issue_id
            )
    refs = await AiUsageService().references(db, user, entries)
    page_url = f"{_base_url(project)}{page_id}/"
    partial_url = f"{page_url}usage/"
    return {
        "rows": await _rows(db, user, entries, refs),
        "total": total,
        "return_to": page_url,
        "pager": pager(
            total, paging, page_url, partial_url, q.prefix, join_query(q.filter_pairs()), prefixed_partial=True
        ),
        "filter": issue_filter(
            q,
            known,
            page_url=page_url,
            partial_url=partial_url,
            suggest_url=f"{page_url}issues/search/",
            testid="as-usage-filter",
            keep=_size_keep(q.with_paging(paging)),
        ),
        "state": q.with_paging(paging),
    }


def activity_context(
    activity: BlockActivity | None,
    labels: dict[int, tuple[str, str]],
    agent_time: SessionAgentTime | None = None,
    state: ActivityState | None = None,
    nav: ActivityNav | None = None,
) -> dict[str, Any] | None:
    """The session's "On the agent's machine" view (``pages/issues/_agent_activity.html``), one page of it;
    ``None`` without any.

    *labels* from ``AgentTimelineService.session_issue_labels``. With *agent_time*, the "By
    issue" table also shows each issue's measured time. *state* and *nav*: its paging and links.
    """
    if activity is None:
        return None
    measured: dict[int | None, dict[str, Any]] = {}
    if agent_time is not None:
        measured = {issue_id: cell for issue_id, t in agent_time.by_issue.items() if (cell := measured_cell(t))}
    view = activity_view(activity, get_locale(), labels, measured)
    return paged_activity(view, state or ActivityState(), nav or ActivityNav(page_url="", partial_url=""))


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


def connection_view(
    connections: list[reads.ConnectionView],
    agent_time: SessionAgentTime | None,
    activity: BlockActivity | None,
    visible: VisibleActivity | None,
) -> dict[str, Any]:
    """Whether the reported work ran beyond the session's connections (by more than :data:`CONNECTION_SLACK`).

    The activity timeline is not split by issue, so it counts only when none
    of the activity is on an issue the reader cannot see.
    """
    starts = [t for t in ((agent_time.first_active_at,) if agent_time else ()) if t is not None]
    ends = [t for t in ((agent_time.last_active_at,) if agent_time else ()) if t is not None]
    if activity is not None and activity.timeline and visible is not None and not visible.hidden:
        starts.append(activity.timeline[0].start)
        ends.append(max(segment.end for segment in activity.timeline))
    first, last = (min(starts) if starts else None), (max(ends) if ends else None)
    if not connections or first is None or last is None:
        return {"beyond": False, "work_start": first, "work_end": last}
    window_start = min(c.started_at for c in connections)
    window_end = max(max(c.ended_at or c.last_activity_at, c.last_activity_at) for c in connections)
    beyond = first < window_start - CONNECTION_SLACK or last > window_end + CONNECTION_SLACK
    return {"beyond": beyond, "work_start": first, "work_end": last}


def _issues_table(
    members: list[tuple[AgentWorkSession, list[reads.LinkView]]],
    agent_time: SessionAgentTime | None,
) -> list[dict[str, Any]]:
    """The Issues section: one row per visible issue (and "No issue"), with the threads that worked there."""
    by_issue: dict[int | None, dict[str, Any]] = {}
    for row, links in members:
        for link in links:
            item = by_issue.setdefault(
                link.issue_id,
                {
                    "issue_id": link.issue_id,
                    "key": link.issue_key,
                    "subject": link.subject,
                    "role": link.role,
                    "threads": [],
                    "steps": 0,
                    "last_at": link.last_at,
                },
            )
            if link.role == ROLE_WORKED:
                item["role"] = ROLE_WORKED
            item["steps"] += link.step_count
            item["last_at"] = max(item["last_at"], link.last_at)
            label = _member_label(row) if row.thread_kind == THREAD_SUBAGENT else {"kind": "main"}
            item["threads"].append({"id": row.id, **label})
    out = []
    for issue_id, item in by_issue.items():
        cell = measured_cell(agent_time.by_issue.get(issue_id)) if agent_time is not None else None
        out.append({**item, "measured": cell})
    return sorted(out, key=lambda i: (i["issue_id"] is None, i["role"] != ROLE_WORKED, -i["last_at"].timestamp()))


async def _account(db: AsyncSession, user_id: int) -> dict[str, Any]:
    account = await db.get(User, user_id)
    return {
        "account_login": account.login if account else "",
        "account_name": (account.display_name or account.login) if account else "",
        "service_account": bool(account and account.is_service_account),
    }


async def _parent_view(db: AsyncSession, user: User, project: Project, row: AgentWorkSession) -> dict[str, Any] | None:
    """The parent session of *row* when the reader may open it, else ``None`` (its id names hidden work)."""
    parent = await reads.parent_view(db, project, user, row)
    if parent is None:
        return None
    return {
        "id": parent.id,
        "client": _own_client(parent.own),
        "external_session_id": parent.own.external_session_id or "",
    }


@router.get("/projects/{project_key}/agent-sessions/by-connection/{window_id}/")
async def agent_session_by_connection(
    request: Request,
    window_id: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Redirect a connection window id (old links, time entries) to the session it belongs to. Needs manage_project.

    The newest session of the window the reader may open; 404 when the window belongs to none of them.
    """
    if not await _can_manage(db, user, project, request):
        raise HTTPException(status_code=403, detail=PERMISSION_DENIED)
    found = await reads.sessions_of_window_for(db, project, user, window_id)
    target = found[0] if found else None
    if target is None:
        raise HTTPException(status_code=404, detail="Agent session not found")
    return RedirectResponse(prefixed(f"{_base_url(project)}{target}/"), status_code=303)


# ---------------------------------------------------------------------------
# The session page's sections
# ---------------------------------------------------------------------------


@dataclass
class SessionBase:
    """What every section of a session page starts from: the row, its visible children and the scope.

    One decision for web and REST (``reads.session_scope``): a stub shows
    nothing of its own, and a subagent of a stub main row shows nothing of the
    main row's client, connections, steps, time or usage.
    """

    row: AgentWorkSession
    children: list[AgentWorkSession]
    child_total: int
    scope: reads.SessionScope

    @property
    def is_subagent(self) -> bool:
        return self.row.thread_kind == THREAD_SUBAGENT

    @property
    def connection_only(self) -> bool:
        return self.row.identity == IDENTITY_CONNECTION

    @property
    def links(self) -> dict[int, list[reads.LinkView]]:
        return self.scope.links

    @property
    def own(self) -> reads.Member:
        return reads.Member(row=self.row, links=self.links.get(self.row.id, []), main_stub=self.scope.main_stub)

    def child_members(self) -> list[reads.Member]:
        """The children as members; a subagent of a stub main row shares nothing with it, not even its steps."""
        return [
            reads.Member(
                row=child,
                links=self.links.get(child.id, []),
                main_stub=child.thread_kind == THREAD_SUBAGENT and not self.links.get(reads.main_id_of(child)),
            )
            for child in self.children
        ]

    def issues_members(self) -> list[tuple[AgentWorkSession, list[reads.LinkView]]]:
        """The rows whose links make the Issues section: the row and, for a parent, its children."""
        own = [(self.row, self.links.get(self.row.id, []))]
        return own + ([] if self.is_subagent else [(c, self.links.get(c.id, [])) for c in self.children])

    @property
    def steps_counted(self) -> bool:
        return self.own.steps_shown and not self.scope.stub


async def session_base(db: AsyncSession, user: User, project: Project, row: AgentWorkSession) -> SessionBase:
    """The :class:`SessionBase` of *row* for *user* (a subagent's children are the subagents it started)."""
    children, child_total = await reads.children_of(db, project, user, row)
    scope = await reads.session_scope(db, project, user, row, [c.id for c in children])
    return SessionBase(row, children, child_total, scope)


def session_issues(rows: list[dict[str, Any]]) -> dict[str, SessionIssue]:
    """The session's issues the reader may see, by key, in the Issues section's order: what every filter
    suggests and matches. The rows come from visible links only."""
    return {
        r["key"]: SessionIssue(issue_id=r["issue_id"], key=r["key"], subject=r["subject"])
        for r in rows
        if r["key"] and r["issue_id"] is not None
    }


def _page_url(project: Project, row_id: int) -> str:
    return f"{_base_url(project)}{row_id}/"


def _size_keep(q: SectionQuery) -> list[tuple[str, str]]:
    """The page size of *q* as the filter form keeps it (a new filter starts at page one)."""
    return [(f"{q.prefix}{k}", v) for k, v in q.paging.params() if k == "per_page"]


def issues_context(project: Project, base: SessionBase, rows: list[dict[str, Any]], q: SectionQuery) -> dict[str, Any]:
    """The context ``pages/agent_sessions/_issues.html`` renders: one page of the Issues section.

    *rows* from :func:`_issues_table`; *q*: ``issues_page``, ``issues_per_page`` and ``issues_issue``
    (a key: the table narrows to that row, or to nothing when it is not one of the rows).
    """
    known = session_issues(rows)
    shown = [r for r in rows if r["key"] == q.issue] if q.issue else rows
    page, paging = page_of(shown, q.paging)
    page_url = _page_url(project, base.row.id)
    partial_url = f"{page_url}issues/"
    return {
        "rows": page,
        "total": len(shown),
        "all_total": len(rows),
        "is_sub": base.is_subagent,
        "steps_counted": base.steps_counted,
        "pager": pager(
            len(shown), paging, page_url, partial_url, q.prefix, join_query(q.filter_pairs()), prefixed_partial=True
        ),
        "filter": issue_filter(
            q,
            known,
            page_url=page_url,
            partial_url=partial_url,
            suggest_url=f"{page_url}issues/search/",
            testid="as-issues-filter",
            keep=_size_keep(q),
        ),
        "state": q.with_paging(paging),
    }


@dataclass
class _Figures:
    """Work activity per thread and session, and the subagents' usage breakdowns, of one page of subagents."""

    by_thread: dict[reads.ThreadKey, reads.ThreadWork]
    by_session: dict[reads.ClientKey, reads.ThreadWork]
    breakdowns: dict[reads.ThreadKey, ThreadUsage]


def _subagent_page(
    base: SessionBase, q: SectionQuery, known: dict[str, SessionIssue]
) -> tuple[list[reads.Member], Paging, int]:
    """The children on *q*'s page: with an issue filter, only those with a visible link to that issue.

    The filter matches only *known* (the issues the filter suggests), so it agrees with its suggestions.
    """
    members = base.child_members()
    if q.issue and q.issue not in known:
        members = []
    elif q.issue:
        members = [m for m in members if any(link.issue_key == q.issue for link in m.issue_links())]
    page, paging = page_of(members, q.paging)
    return page, paging, len(members)


async def _figures(
    db: AsyncSession, user: User, project: Project, base: SessionBase, page: list[reads.Member]
) -> _Figures:
    """The work and breakdowns of the row itself and of the children on *page* only (two queries at most)."""
    main = base.scope.main
    keys = [k for k in [reads.client_key(main)] if k is not None]
    keys += [k for m in page if not m.is_subagent and (k := reads.client_key(m.row)) is not None]
    by_thread, by_session = await reads.work_by_thread(db, user, project, keys)
    priced = [
        key
        for m in [base.own, *page]
        if m.is_subagent and m.links and not m.main_stub and (key := reads.thread_key_of(m.row)) is not None
    ]
    breakdowns = await thread_usage(db, user, project, priced, by_thread, by_session)
    return _Figures(by_thread, by_session, breakdowns)


def subagents_context(
    project: Project,
    base: SessionBase,
    q: SectionQuery,
    page: list[reads.Member],
    paging: Paging,
    matched: int,
    figures: _Figures,
    known: dict[str, SessionIssue],
) -> dict[str, Any]:
    """The context ``pages/agent_sessions/_subagents.html`` renders: one page of the Subagents section.

    *q*: ``subagents_page``, ``subagents_per_page`` and ``subagents_issue`` (only the subagents with a
    visible link to that issue). The heading's count stays ``child_total``.
    """
    now = utcnow()
    base_url = _base_url(project)
    rows = []
    for member in page:
        child = member.row
        child_stub = not member.links
        thread_key = reads.thread_key_of(child)
        child_key = reads.client_key(child)
        is_session = child.thread_kind != THREAD_SUBAGENT
        work = None
        if child_key is not None and thread_key is not None and not child_stub:
            work = figures.by_session.get(child_key) if is_session else figures.by_thread.get(thread_key)
        rows.append(
            {
                "id": child.id,
                "url": f"{base_url}{child.id}/",
                **_member_label(child, stub=child_stub),
                "state": member.state(now),
                "issues": _issue_chips(member.issue_links()),
                "about": None if is_session else _about(work),
                "breakdown": _breakdown_cell(figures.breakdowns.get(thread_key)) if thread_key is not None else None,
                "work": _work_cell(work),
                "steps": member.step_count,
                "steps_counted": member.steps_shown,
            }
        )
    page_url = _page_url(project, base.row.id)
    partial_url = f"{page_url}subagents/"
    return {
        "rows": rows,
        "total": matched,
        "loaded": len(base.children),
        "child_total": base.child_total,
        "pager": pager(
            matched, paging, page_url, partial_url, q.prefix, join_query(q.filter_pairs()), prefixed_partial=True
        ),
        "filter": issue_filter(
            q,
            known,
            page_url=page_url,
            partial_url=partial_url,
            suggest_url=f"{page_url}issues/search/",
            testid="as-subagents-filter",
            keep=_size_keep(q),
        ),
        "state": q.with_paging(paging),
    }


def _activity_nav(project: Project, row_id: int, known: dict[str, SessionIssue]) -> ActivityNav:
    page_url = _page_url(project, row_id)
    return ActivityNav(
        page_url=page_url,
        partial_url=f"{page_url}activity/",
        suggest_url=f"{page_url}issues/search/",
        issues=known,
    )


async def _activity_parts(
    db: AsyncSession, user: User, project: Project, base: SessionBase
) -> tuple[SessionAgentTime | None, BlockActivity | None, dict[int, tuple[str, str]]]:
    """The session's measured agent time (a main row's only), its work activity and the labels of its issues."""
    scope = base.scope
    agent_time = (
        None
        if base.is_subagent or not scope.shows_own_work
        else await _agent_time.for_session(db, user, project, scope.main)
    )
    activity = (
        None
        if scope.stub
        else await _timeline.activity_for_session(
            db, user, project, scope.main, thread=base.row.thread if base.is_subagent else None
        )
    )
    labels = await _timeline.session_issue_labels(db, user, activity, agent_time.by_issue if agent_time else ())
    return agent_time, activity, labels


def _issues_rows(base: SessionBase, agent_time: SessionAgentTime | None) -> list[dict[str, Any]]:
    return _issues_table(base.issues_members(), agent_time)


@router.get("/projects/{project_key}/agent-sessions/{session_id}/", response_class=HTMLResponse)
async def agent_session_detail(
    request: Request,
    session_id: int,
    user: WebUser,
    project: ProjectForReader,
    page: str = "",
    per_page: str = "",
    thread: str = "",
    db: AsyncSession = DB_SESSION,
) -> Response:
    """One session (a parent, a subagent or a "connection only" one): its issues, subagents, time, steps and usage.

    Needs manage_project. Each section keeps its state in the query and loads its pages in place:
    ``page``/``per_page``/``thread`` the steps (``.../timeline/``); ``issues_page``/``issues_per_page``/
    ``issues_issue`` the Issues (``.../issues/``); ``subagents_*`` the Subagents (``.../subagents/``);
    ``usage_*`` the AI usage (``.../usage/``); ``act_*`` "On the agent's machine" (``.../activity/``,
    see ``ActivityState``). Every ``*_issue`` filter takes an issue key of the session.
    """
    row = await _managed_row(request, db, user, project, session_id)
    params = request.query_params
    base = await session_base(db, user, project, row)
    is_subagent, connection_only = base.is_subagent, base.connection_only
    scope = base.scope
    main, links, stub = scope.main, scope.links, scope.stub
    main_own = scope.main_own
    connections = scope.connections
    window_ids = [c.id for c in connections]
    stub_times = scope.times

    agent_time, activity, labels = await _activity_parts(db, user, project, base)
    visible = VisibleActivity.of(activity, labels)
    issue_rows = _issues_rows(base, agent_time)
    known = session_issues(issue_rows)

    subagents_q = SectionQuery.read("subagents_", params)
    sub_page, sub_paging, matched = _subagent_page(base, subagents_q, known)
    figures = await _figures(db, user, project, base, sub_page)
    own = base.own
    own_fields = scope.own
    own_thread = reads.thread_key_of(row)
    now = utcnow()

    await _audit.log_resource_viewed(
        db,
        user_id=user.id,
        resource="agent_session",
        resource_key=str(row.id),
        resource_id=row.id,
        project_id=project.id,
        request=request,
        extra={"agent_session_ids": window_ids},
    )
    timeline = None
    if scope.shows_own_work:
        child_stubs = [(c, not links.get(c.id)) for c in base.children]
        timeline = await timeline_context(
            db, user, project, row.id, step_source(scope, child_stubs), section_paging(page, per_page), thread
        )
    usage = None
    if not (is_subagent or connection_only or not scope.shows_own_work):
        usage = await usage_context(db, user, project, row.id, main, SectionQuery.read("usage_", params), known)
    by_thread = figures.by_thread
    return get_templates().TemplateResponse(
        request,
        "pages/projects/agent_session_detail.html",
        context={
            "user": user,
            "active_page": "agent_sessions",
            "active_project": project,
            "project": project,
            "session": {
                "id": row.id,
                **(await _account(db, row.user_id)),
                "kind": "subagent" if is_subagent else ("connection" if connection_only else "main"),
                "client": _own_client(main_own) if main_own.client_name else "",
                "tool": "" if stub else (main_own.tool_slug or ""),
                "client_type": connections[0].client_type if connections else "",
                "external_session_id": "" if stub else (main_own.external_session_id or ""),
                "stub": stub,
                "agent_type": own_fields.agent_type or "",
                "thread": _short_thread(own_fields.thread),
                "basis": "" if is_subagent or stub else _basis(row, [c.match for c in connections]),
                "state": own.state(now),
                # A stub never shows its own times: its visible descendants', or none.
                "started_at": (stub_times[0] if stub_times else None) if stub else own.started_at,
                "last_activity_at": (stub_times[1] if stub_times else None) if stub else own.last_activity_at,
                "ended_at": None if stub else row.ended_at,
                "steps": own.step_count,
                "steps_counted": base.steps_counted,
                "steps_truncated": row.steps_truncated and scope.shows_own_work,
                "step_read_limit": STEP_READ_LIMIT,
                # A stub subagent (seen only for a subagent it started) shows no time or work of its own.
                "about": _about(by_thread.get(own_thread)) if is_subagent and own_thread and not stub else None,
                "work": _work_cell(by_thread.get(own_thread)) if is_subagent and own_thread and not stub else None,
                "breakdown": (
                    _breakdown_cell(figures.breakdowns.get(own_thread)) if is_subagent and own_thread else None
                ),
                # Where a subagent's session usage is: its main row, when the reader may see it.
                "main_id": main.id if is_subagent and scope.shows_own_work and main.id != row.id else None,
            },
            "parent": await _parent_view(db, user, project, row),
            "issues": issues_context(project, base, issue_rows, SectionQuery.read("issues_", params)),
            "subagents": subagents_context(project, base, subagents_q, sub_page, sub_paging, matched, figures, known),
            "child_total": base.child_total,
            "connections": connections,
            "timeline": timeline,
            "usage": usage,
            "activity": activity_context(
                activity, labels, agent_time, ActivityState.read(params), _activity_nav(project, row.id, known)
            ),
            "agent_time": agent_time_view(agent_time, visible) if agent_time else None,
            "connection": connection_view(connections, agent_time, activity, visible),
            "agent_time_guide_url": AGENT_TIME_GUIDE_URL,
            "reporter_guide_url": REPORTER_GUIDE_URL,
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
    thread: str = "",
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The session's steps alone, for pages that embed them (htmx). Needs manage_project.

    ``thread`` filters them: ``main``, ``unassigned`` or a subagent's session id.
    """
    row = await _managed_row(request, db, user, project, session_id)
    source = await session_step_source(db, project, user, row)
    timeline = await timeline_context(db, user, project, row.id, source, section_paging(page, per_page), thread)
    response = get_templates().TemplateResponse(
        request, "pages/agent_sessions/_timeline.html", context={"user": user, "timeline": timeline}
    )
    shown = timeline["pager"]
    pairs = parse_qsl(shown["query"]) + shown["paging"].params()
    push_url(request, response, _page_url(project, row.id), ("page", "per_page", "thread"), pairs)
    return response


@router.get("/projects/{project_key}/agent-sessions/{session_id}/usage/", response_class=HTMLResponse)
async def agent_session_usage(
    request: Request,
    session_id: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """One page of the session's AI usage alone, for the session page's in-place paging. Needs manage_project.

    Takes the page's ``usage_page``, ``usage_per_page`` and ``usage_issue``.
    """
    row = await _managed_row(request, db, user, project, session_id)
    base = await session_base(db, user, project, row)
    if not base.scope.shows_own_work:
        # A stub's usage is its own work: not shown (as on its page).
        raise HTTPException(status_code=404, detail="Agent session not found")
    known = session_issues(_issues_rows(base, None))
    q = SectionQuery.read("usage_", request.query_params)
    usage = await usage_context(db, user, project, row.id, base.scope.main, q, known)
    response = get_templates().TemplateResponse(
        request, "pages/agent_sessions/_usage.html", context={"user": user, "usage": usage}
    )
    push_url(request, response, _page_url(project, row.id), q.prefix, usage["state"].pairs())
    return response


@router.get("/projects/{project_key}/agent-sessions/{session_id}/issues/", response_class=HTMLResponse)
async def agent_session_issues(
    request: Request,
    session_id: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """One page of the session's Issues section alone (``issues_page``, ``issues_per_page``, ``issues_issue``)."""
    row = await _managed_row(request, db, user, project, session_id)
    base = await session_base(db, user, project, row)
    agent_time = (
        None
        if base.is_subagent or not base.scope.shows_own_work
        else await _agent_time.for_session(db, user, project, base.scope.main)
    )
    q = SectionQuery.read("issues_", request.query_params)
    issues = issues_context(project, base, _issues_rows(base, agent_time), q)
    response = get_templates().TemplateResponse(
        request, "pages/agent_sessions/_issues.html", context={"user": user, "issues": issues}
    )
    push_url(request, response, _page_url(project, row.id), q.prefix, issues["state"].pairs())
    return response


@router.get("/projects/{project_key}/agent-sessions/{session_id}/subagents/", response_class=HTMLResponse)
async def agent_session_subagents(
    request: Request,
    session_id: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """One page of the session's Subagents section alone (``subagents_page``, ``subagents_per_page``,
    ``subagents_issue``)."""
    row = await _managed_row(request, db, user, project, session_id)
    base = await session_base(db, user, project, row)
    q = SectionQuery.read("subagents_", request.query_params)
    known = session_issues(_issues_rows(base, None))
    page, paging, matched = _subagent_page(base, q, known)
    figures = await _figures(db, user, project, base, page)
    subagents = subagents_context(project, base, q, page, paging, matched, figures, known)
    response = get_templates().TemplateResponse(
        request, "pages/agent_sessions/_subagents.html", context={"user": user, "subagents": subagents}
    )
    push_url(request, response, _page_url(project, row.id), q.prefix, subagents["state"].pairs())
    return response


@router.get("/projects/{project_key}/agent-sessions/{session_id}/activity/", response_class=HTMLResponse)
async def agent_session_activity(
    request: Request,
    session_id: int,
    user: WebUser,
    project: ProjectForReader,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """ "On the agent's machine" alone, one page of it (the ``act_*`` parameters, see ``ActivityState``)."""
    row = await _managed_row(request, db, user, project, session_id)
    base = await session_base(db, user, project, row)
    agent_time, activity, labels = await _activity_parts(db, user, project, base)
    if activity is None:
        raise HTTPException(status_code=404, detail="Agent session not found")
    known = session_issues(_issues_rows(base, None))
    state = ActivityState.read(request.query_params)
    view = activity_context(activity, labels, agent_time, state, _activity_nav(project, row.id, known))
    response = get_templates().TemplateResponse(
        request,
        "pages/agent_sessions/_activity.html",
        context={"user": user, "activity": view, "session": {"id": row.id}},
    )
    push_url(request, response, _page_url(project, row.id), "act_", view["state"].pairs() if view else [])
    return response


@router.get("/projects/{project_key}/agent-sessions/{session_id}/issues/search/")
async def agent_session_issue_search(
    request: Request,
    session_id: int,
    user: WebUser,
    project: ProjectForReader,
    q: str = "",
    offset: int = 0,
    limit: int = 20,
    db: AsyncSession = DB_SESSION,
) -> Response:
    """The issue filters' suggestions: the session's issues *user* may see, matching *q*. Needs manage_project.

    Only the rows of the session's Issues section (visible links), never other issues of the project.
    """
    row = await _managed_row(request, db, user, project, session_id)
    base = await session_base(db, user, project, row)
    known = session_issues(_issues_rows(base, None))
    return JSONResponse(suggestions(known.values(), q[:100], offset, limit))
