"""The Agents tab of an issue: what agents did for it, and what it cost, one block per agent session tree.

- ``/partials/issues/{key}/agents/``: the tab, loaded by htmx when it opens on
  the issue page, and swapped in again by its own links;
- ``/issue/{key}/agents/``: the same view as a page of its own, so the
  sub-issue switch and the pages also work without JavaScript.

Each block is a session tree of the agent sessions read model that worked on
the issue (``AgentTimelineService``): the account and client, the state, the
members that worked on the issue (the parent when it did, each subagent and
child session that did) with their time, work and steps there, one line for
the tree's other members, the counters and newest steps of the members'
connections that name this issue or none (the session page has them all),
and the AI cost of the members' client sessions on this issue.

Links go straight to the session pages (``/projects/{key}/agent-sessions/{id}/``),
which apply the same visibility rules: a stub (a row without a visible link of
its own) shows nothing of its own here either.

Who sees it: the readers of the issue with ``manage_project`` in its project
(or an administrator), as for the agent session pages, whose steps come from
the same audit rows. An issue the reader cannot see is a 404 before the
permission is checked, so the 403 says nothing about hidden issues. The cost
line needs ``view_ai_usage`` too and shows only the entries the reader may
read there. Each request spends one AI report from the reader's budget, as
the AI usage tab does.

A block whose members' reporter sent work activity (``agent_work_activities``)
on the issue has a second section, "On the agent's machine", beside the steps
("In Specivo"). Every name in it is rendered as escaped text, never as a link.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated, Any, ClassVar

from babel.dates import format_timedelta
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.ai_report_limits import enforce_ai_report_rate_limit
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import get_locale
from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.role import AI_USAGE_VISIBILITY_ALL
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.agent_timeline_service import (
    BLOCKS_PER_PAGE,
    AgentBlock,
    AgentPage,
    AgentTimelineService,
    BlockCost,
    IssueMember,
    StepRows,
)
from specivo.services.audit_search_text import shown_details
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import Permission, ai_usage_visibility, check_permission
from specivo.web.deps import PERMISSION_DENIED, get_templates, require_user
from specivo.web.pages.agent_activity_view import ActivityNav, ActivityState, activity_view, paged_activity
from specivo.web.pages.agent_session_sections import join_query
from specivo.web.pages.agent_sessions import (
    _about,
    _detail_items,
    _own_client,
    _short_thread,
    _work_cell,
    measured_cell,
)
from specivo.web.pages.ai_issue_usage import TabState
from specivo.web.pages.ai_spend_reports.view import _short_int
from specivo.web.pages.ai_usage._common import _fmt_int, _project_for
from specivo.web.project_navigation import load_project_navigation

router = APIRouter(tags=["web-issue-agents"], include_in_schema=False)

_timeline = AgentTimelineService()
_issues = IssueService()

#: Detail keys of a step that say nothing to a reader: delivery and call ids, the raw event name.
_HIDDEN_DETAILS = frozenset({"event", "delivery_id", "tool_call_id", "turn_id", "child_session_id"})


class AgentsTabState(TabState):
    """The Agents tab's URL state: the sub-issue switch and the page of blocks."""

    segment: ClassVar[str] = "agents"
    page_sizes: ClassVar[tuple[int, ...]] = (BLOCKS_PER_PAGE,)


async def can_view_agents(db: AsyncSession, user: User, project: Project, request: Request | None = None) -> bool:
    """Whether *user* may see the Agents tab of the project's issues: ``manage_project`` or an administrator."""
    if user.is_anonymous:
        return False
    return await check_permission(user, project.id, Permission.MANAGE_PROJECT, db, request=request)


def _duration(start: datetime, end: datetime) -> str:
    return format_timedelta(max(end - start, timedelta(0)), threshold=1.0, locale=get_locale())


def session_url(project: Project, row_id: int) -> str:
    """The session page of read model row *row_id* (visible under the same rules as the tab)."""
    return f"/projects/{project.key}/agent-sessions/{row_id}/"


def _cost_view(cost: BlockCost | None, locale: str) -> dict[str, Any] | None:
    if cost is None:
        return None
    return {
        "entries": cost.entries,
        "tokens": _fmt_int(cost.tokens, locale),
        "tokens_short": _short_int(cost.tokens, locale),
        "spend": cost.marginal.total.format(locale) if cost.marginal is not None else "",
        "spend_unconverted": bool(cost.marginal and cost.marginal.has_unconverted),
        "api": cost.api_equivalent.total.format(locale) if cost.api_equivalent is not None else "",
        "profiles": cost.profiles,
        "unattended": cost.unattended,
        "truncated": cost.truncated,
    }


def _steps(project: Project, steps: StepRows | None, detail_url: str, user: User) -> dict[str, Any]:
    """The block's newest steps, in the shape ``pages/agent_sessions/_timeline.html`` renders."""
    steps = steps or StepRows([], 0)

    def _details(item: SecurityAuditLog) -> dict[str, Any]:
        return {k: v for k, v in shown_details(item, user).items() if k not in _HIDDEN_DETAILS}

    return {
        "rows": [
            {
                "created_at": item.created_at,
                "event_type": item.event_type,
                "tool": str(item.details.get("tool") or ""),
                "details": _detail_items(_details(item)),
                "project_key": project.key if item.project_id == project.id else "",
            }
            for item in steps.rows
        ],
        "total": steps.total,
        "more_url": detail_url,
    }


def _member_view(project: Project, page: AgentPage, member: IssueMember, now: datetime) -> dict[str, Any]:
    """One member that worked on the issue: what it is, its state, and its time, work and steps there."""
    own = member.own
    thread_key = member.thread_key
    work = page.work.get(thread_key) if thread_key is not None else None
    client_key = member.client_key
    return {
        "id": member.id,
        "url": session_url(project, member.id),
        "kind": member.kind,
        "agent_type": own.agent_type or "",
        "thread": _short_thread(own.thread),
        "client": _own_client(own),
        "state": member.state(now),
        "measured": measured_cell(page.measured.get(client_key))
        if member.kind != "subagent" and client_key is not None
        else None,
        "about": _about(work) if member.kind == "subagent" else None,
        "work": _work_cell(work),
        "steps": member.step_count,
        "steps_counted": member.row.steps_basis != "none" and not member.main_stub,
        "first_at": member.first_at,
        "last_at": member.last_at,
    }


def _activity_nav(state: TabState, block_id: int) -> ActivityNav:
    """The links of a block's "On the agent's machine": the tab page and partial, with the tab's state and
    ``act`` (the block they apply to); the partial answers the whole tab, so the block's section is selected."""
    return ActivityNav(
        page_url=f"/issue/{state.issue_key}/{state.segment}/",
        partial_url=f"/partials/issues/{state.issue_key}/{state.segment}/",
        query=join_query(state.query(), [("act", str(block_id))]),
        select=f"#sp-activity-{block_id}",
    )


def _block_view(
    user: User,
    project: Project,
    page: AgentPage,
    block: AgentBlock,
    sees_all_cost: bool,
    now: datetime,
    locale: str,
    tab: TabState,
    activity: ActivityState,
) -> dict[str, Any]:
    """One block as the template shows it.

    A block has a cost line when it has usage the reader may read, or, for a
    reader who sees every entry of the project, a "not reported yet" line: to
    a reader who sees only some entries, a missing cost says nothing.
    """
    counters = page.counters.get(block.id)
    own = block.own
    detail_url = session_url(project, block.id)
    resolved = sorted((counters.approvals_resolved if counters else {}).items(), key=lambda kv: (-kv[1], kv[0]))
    members = [_member_view(project, page, member, now) for member in block.members]
    return {
        "id": block.id,
        "detail_url": detail_url,
        "account_login": block.account.login,
        "account_name": block.account.display_name,
        "service_account": block.account.is_service_account,
        "stub": block.stub,
        "client": _own_client(own),
        "client_types": block.client_types,
        "external_session_id": own.external_session_id or "",
        "state": block.state(counters, now),
        "started_at": block.first_at,
        "last_activity_at": block.last_at,
        "ended_at": block.ended_at,
        "duration": _duration(block.first_at, block.last_at),
        "members": members,
        "member_total": block.member_total,
        "members_beyond": max(block.member_total - len(members), 0),
        "other_members": block.other_members,
        "tool_calls": counters.tool_calls if counters else 0,
        "approvals_requested": counters.approvals_requested if counters else 0,
        "approvals_resolved": resolved,
        "approvals_resolved_total": sum(n for _c, n in resolved),
        # "Not reported yet" only where usage could be shown: not for members that share a stub's client session.
        "cost_visible": page.costs is not None
        and (block.id in page.costs or (sees_all_cost and any(m.shows_own_work for m in block.members))),
        "cost": _cost_view((page.costs or {}).get(block.id), locale),
        "has_connection": bool(block.window_ids),
        "timeline": _steps(project, page.steps.get(block.id), detail_url, user),
        "activity": paged_activity(
            activity_view(page.activities.get(block.id), locale), activity, _activity_nav(tab, block.id)
        ),
    }


def _blocks(
    user: User,
    project: Project,
    page: AgentPage,
    sees_all_cost: bool,
    tab: TabState,
    activity: tuple[int | None, ActivityState],
) -> list[dict[str, Any]]:
    """The page's blocks; *activity* is the block the ``act_*`` paging applies to and its state."""
    locale = get_locale()
    now = utcnow()
    chosen, state = activity
    unpaged = ActivityState()
    return [
        _block_view(
            user,
            project,
            page,
            block,
            sees_all_cost,
            now,
            locale,
            tab,
            state if block.id == chosen else unpaged,
        )
        for block in page.blocks
    ]


def _activity_state(request: Request) -> tuple[int | None, ActivityState]:
    """``act`` (the block id the activity's paging applies to) and its ``act_*`` state from the query."""
    raw = request.query_params.get("act", "")
    block = int(raw) if raw.isascii() and raw.isdecimal() and len(raw) <= 12 else None
    return block, ActivityState.read(request.query_params)


async def _context(
    request: Request, response: Response, db: AsyncSession, user: User, issue_ref: str, sub: str, page_number: str
) -> dict[str, Any]:
    """Everything the tab shows. ``NotFoundError`` for an issue the reader cannot see, 403 without the permission."""
    issue = await _issues.get_by_display_key(db, issue_ref, user=user)
    project = await _project_for(db, user, issue.project_key)
    if not await can_view_agents(db, user, project, request):
        raise HTTPException(status_code=403, detail=PERMISSION_DENIED)
    await enforce_ai_report_rate_limit(request, response, user)
    has_children = bool(await db.scalar(select(exists().where(Issue.parent_id == issue.id))))
    state = AgentsTabState.read(issue.display_key, has_children, sub, page_number, "")
    # ai_usage_visibility is None without view_ai_usage, else "own" or "all".
    visibility = await ai_usage_visibility(db, user, project)
    cost_visible = visibility is not None
    page = await _timeline.page(
        db,
        user,
        project,
        issue,
        include_subtree=state.sub,
        offset=state.offset,
        limit=state.limit,
        with_cost=cost_visible,
    )
    # The service settles a page past the end on the last page.
    state.page = page.offset // state.per_page + 1
    current = state.page - 1
    last_page = (page.total - 1) // state.limit if page.total else 0
    return {
        "user": user,
        "issue": issue,
        "project": project,
        "state": state,
        "blocks": _blocks(user, project, page, visibility == AI_USAGE_VISIBILITY_ALL, state, _activity_state(request)),
        "total": page.total,
        "first": state.offset + 1 if page.total else 0,
        "last": min(state.offset + state.limit, page.total),
        "prev": state.link(page=state.page - 1) if current > 0 else None,
        "next": state.link(page=state.page + 1) if current < last_page else None,
        "sub_links": {"on": state.link(sub=True, page=1), "off": state.link(sub=False, page=1)},
        "sessions_url": f"/projects/{project.key}/agent-sessions/?issue={issue.display_key}",
    }


@router.get("/partials/issues/{issue_ref}/agents/", response_class=HTMLResponse)
async def issue_agents_partial(
    issue_ref: str,
    request: Request,
    response: Response,
    user: Annotated[User, Depends(require_user)],
    db: AsyncSession = DB_SESSION,
    sub: str = Query(""),
    page: str = Query(""),
) -> Response:
    """The issue's Agents tab (loaded when opened, and by the tab's own links)."""
    try:
        context = await _context(request, response, db, user, issue_ref, sub, page)
    except NotFoundError:
        return HTMLResponse("", status_code=404)
    return get_templates().TemplateResponse(request, "pages/issues/_agents_tab.html", context=context)


@router.get("/issue/{issue_ref}/agents/", response_class=HTMLResponse)
async def issue_agents_page(
    issue_ref: str,
    request: Request,
    response: Response,
    user: Annotated[User, Depends(require_user)],
    db: AsyncSession = DB_SESSION,
    sub: str = Query(""),
    page: str = Query(""),
) -> Response:
    """The issue's Agents tab as a page of its own: the tab's links without JavaScript."""
    context = await _context(request, response, db, user, issue_ref, sub, page)
    context["active_project"] = context["project"]
    await load_project_navigation(request, db, user, context["project"])
    return get_templates().TemplateResponse(request, "pages/issues/agents.html", context=context)
