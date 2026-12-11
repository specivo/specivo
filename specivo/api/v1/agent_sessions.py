"""Agent session endpoints: a project's sessions, one session, and its tool calls from the audit log.

A session is a row of the agent sessions read model (``agent_work_sessions``):
a client session's main thread, one of its subagents, or a "connection only"
one; ids are read model ids. The list pages over parents, each with its
children. Visibility comes from the issue links
(``specivo.services.agent_work_session_reads``): a session is listed when it
has a link in the project to an issue the caller may see, and hidden issues
are left out of every field.

The list needs access to the project; a session's detail and its tool calls
need ``manage_project`` there (or an administrator), because the audit rows can
name issues and wiki pages across the account's work. So does the list of API
client windows (``kind=api``: REST key use with no agent identity), which
names accounts and API keys; without the permission it is empty. An agent
reads these only while its person holds ``manage_project`` there too
(``agent_read_guard``): a 403 (audited), or an empty list of API clients.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError, PermissionDeniedError
from specivo.core.security import get_current_user
from specivo.models.agent_work_session import AgentWorkSession
from specivo.models.project import Project
from specivo.models.user import User
from specivo.schemas.agent_session import (
    AgentSessionByConnectionOut,
    AgentSessionConnectionOut,
    AgentSessionDetailOut,
    AgentSessionEventOut,
    AgentSessionOut,
    AgentSessionParentOut,
    SessionAgentTimeOut,
    session_agent_time_out,
    session_work_activity_out,
)
from specivo.schemas.agent_session_views import match_of, member_out, tree_out
from specivo.schemas.common import PaginatedResponse
from specivo.services import agent_read_guard
from specivo.services import agent_work_session_reads as reads
from specivo.services.agent_session_figures import figures_for, session_days
from specivo.services.agent_session_service import PROJECT_FREE_TOOLS, AgentSessionService
from specivo.services.agent_session_steps import session_step_source, steps_page
from specivo.services.agent_session_usage import session_entries
from specivo.services.agent_step_attribution import BASIS_CONNECTION, BASIS_THREAD_TIME
from specivo.services.agent_time_service import AgentTimeService
from specivo.services.agent_timeline_service import AgentTimelineService
from specivo.services.agent_work_summary import VisibleActivity
from specivo.services.permission_service import Permission, check_permission
from specivo.services.project_service import ProjectService
from specivo.services.security_audit_service import SecurityAuditService, project_rows_clause

router = APIRouter(prefix="/projects/{project_key}/agent-sessions", tags=["agent-sessions"])
_project_service = ProjectService()
_session_service = AgentSessionService()
_audit = SecurityAuditService()
_timeline = AgentTimelineService()
_agent_time = AgentTimeService()

#: Tool calls per page of a session's events, by default.
EVENTS_PAGE_LIMIT = 50


@dataclass
class SessionListQuery:
    """The list's query parameters."""

    offset: int = Query(0, ge=0)
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT, description="Parents per page")
    account: str | None = Query(None, max_length=100, description="Only the sessions of the account with this login.")
    issue: str | None = Query(
        None, max_length=50, description="Only the sessions with a member that worked on this issue (key)."
    )
    active: bool | None = Query(
        None, description="true: only open sessions (active within the session timeout); false: only the others."
    )
    session: str | None = Query(None, max_length=200, description="Only the sessions of this client session id.")
    external_session_id: str | None = Query(None, max_length=200, description="Alias of session.")
    children: bool = Query(
        True, description="false: leave children empty (child_count and children_truncated stay), for a lighter page."
    )
    kind: Literal["agent", "api"] = Query(
        "agent",
        description=(
            "agent: agent sessions. api: windows of REST key use with no agent identity (curl, scripts, CI) that"
            " wrote in the project, with account and API key name; tool_call_count, started_at and"
            " last_activity_at are then their audited calls in this project, first and last. Needs manage_project,"
            " else empty."
        ),
    )


async def _readable_project(db: AsyncSession, project_key: str, user: User) -> Project:
    project = await _project_service.get_by_key(db, project_key)
    await _project_service.require_project_access(db, project, user)
    return project


async def _require_inspect(db: AsyncSession, project: Project, user: User, request: Request) -> None:
    """403 (audited) unless *user* holds ``manage_project`` in *project*, and an agent's person too."""
    if not await check_permission(user, project.id, Permission.MANAGE_PROJECT, db, request=request):
        raise PermissionDeniedError("You do not have permission to inspect agent sessions in this project")
    await agent_read_guard.require(db, user, Permission.MANAGE_PROJECT, project.id)


async def _managed_session(
    db: AsyncSession, project_key: str, session_id: int, user: User, request: Request
) -> tuple[Project, AgentWorkSession]:
    """The project and its session *session_id*, for a caller with ``manage_project`` there.

    403 (audited) without the permission, checked before the session is
    looked up so session ids cannot be probed; 404 for a session that is not
    one of the project's sessions the caller may see.
    """
    project = await _readable_project(db, project_key, user)
    await _require_inspect(db, project, user, request)
    row = await reads.get_for_project(db, project, session_id, user)
    return project, row


@router.get("/", response_model=PaginatedResponse[AgentSessionOut])
async def list_agent_sessions(
    project_key: str,
    q: Annotated[SessionListQuery, Depends()],
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PaginatedResponse[AgentSessionOut]:
    """List a project's agent sessions (or, with ``kind=api``, its API client windows), most recently active first.

    Parents only, each with its children (at most 50; ``child_count`` is the
    whole number). Sessions whose every issue link is hidden from the caller
    are left out, and so are the hidden issues of the others.
    """
    project = await _readable_project(db, project_key, current_user)
    if q.kind == "api":
        return await _api_client_page(db, project, current_user, q)
    filters = await reads.filters_for(
        db,
        project,
        current_user,
        account=q.account,
        issue_ref=q.issue,
        active=q.active,
        external_session_id=q.session or q.external_session_id,
    )
    empty = PaginatedResponse[AgentSessionOut](total_count=0, offset=q.offset, limit=q.limit, items=[])
    if filters is None:
        return empty
    page = await reads.list_for_project(db, project, current_user, filters, offset=q.offset, limit=q.limit)
    parent_ids = {m.row.parent_id for tree in page.trees for m in tree.members if m.row.parent_id is not None}
    shown = await reads.visible_row_ids(db, project, current_user, parent_ids)
    members = [m for tree in page.trees for m in (tree.members if q.children else [tree.root])]
    figures = await figures_for(db, current_user, project, members)
    sources = await check_permission(current_user, project.id, Permission.VIEW_AI_USAGE, db)
    items = [tree_out(tree, figures, shown, children=q.children, sources=sources) for tree in page.trees]
    return PaginatedResponse[AgentSessionOut](total_count=page.total, offset=q.offset, limit=q.limit, items=items)


async def _api_client_page(
    db: AsyncSession, project: Project, user: User, q: SessionListQuery
) -> PaginatedResponse[AgentSessionOut]:
    """The project's API client windows for a caller with ``manage_project``; an empty page for anyone else."""
    empty = PaginatedResponse[AgentSessionOut](total_count=0, offset=q.offset, limit=q.limit, items=[])
    if not await agent_read_guard.holds(db, user, Permission.MANAGE_PROJECT, project.id):
        return empty
    filters = await _session_service.filters_for(
        db,
        project.id,
        user,
        account=q.account,
        issue_ref=q.issue,
        active=q.active,
        external_session_id=q.session or q.external_session_id,
    )
    if filters is None:
        return empty
    windows, total = await _session_service.list_api_clients(db, project.id, filters, offset=q.offset, limit=q.limit)
    return PaginatedResponse[AgentSessionOut](
        total_count=total,
        offset=q.offset,
        limit=q.limit,
        items=[
            AgentSessionOut(
                id=w.session.id,
                kind="api",
                user_id=w.session.user_id,
                account_login=w.account_login,
                client_name=w.session.client_name,
                client_version=w.session.client_version,
                client_type=w.session.client_type,
                client_kind="api",
                api_key_id=w.session.api_key_id,
                api_key_name=w.api_key_name,
                # The window's use in this project only, never elsewhere.
                tool_call_count=w.calls,
                started_at=w.first_use,
                last_activity_at=w.last_use,
                ended_at=w.session.ended_at,
            )
            for w in windows
        ],
    )


@router.get("/by-connection/{window_id}/", response_model=AgentSessionByConnectionOut)
async def get_agent_session_by_connection(
    project_key: str,
    window_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> AgentSessionByConnectionOut:
    """The project's sessions a connection window belongs to, for a client that holds a window id.

    Needs manage_project (checked before the window is looked up). 404 when
    the window belongs to none of the sessions the caller may open in the
    project, whether it exists or not.
    """
    project = await _readable_project(db, project_key, current_user)
    await _require_inspect(db, project, current_user, request)
    # Only sessions with a visible link of their own: a stub keeps its connections to itself.
    found = await reads.sessions_of_window_for(db, project, current_user, window_id)
    if not found:
        raise NotFoundError("Agent session not found")
    return AgentSessionByConnectionOut(session_id=found[0], session_ids=found)


@router.get("/{session_id}/", response_model=AgentSessionDetailOut)
async def get_agent_session(
    project_key: str,
    session_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> AgentSessionDetailOut:
    """One agent session of the project: the list's item plus its connections, days, parent, children and figures.

    Needs manage_project. Works for a subagent id too: ``parent`` is set and
    ``connections`` are the parent's. ``agent_time`` is the session's
    measured agent time in the project under the rules of the issue agent
    time read (a subagent: its time "about", ``approximate``).
    ``work_activity`` is what the ai-usage reporter said the agent did on its
    own machine, over its issues and days in this project (a subagent: its
    thread only), from activity anchored to usage entries the caller may
    read; absent when there is none. ``children`` are the direct children the
    caller may see (at most 500): for a subagent, the subagents it started. A session seen only as the parent of
    visible work (an outline) returns none of its own fields.
    """
    project, row = await _managed_session(db, project_key, session_id, current_user, request)
    is_subagent = row.thread_kind == "subagent"
    # A subagent's children are the subagents it started.
    children, child_total = await reads.children_of(db, project, current_user, row)
    # One decision for web and REST (reads.session_scope).
    scope = await reads.session_scope(db, project, current_user, row, [c.id for c in children])
    main, stub = scope.main, scope.stub
    member = reads.Member(row=row, links=scope.links.get(row.id, []), main_stub=scope.main_stub)
    # A subagent of a stub main row shares nothing with it, not even the steps assigned to it.
    kids = [
        reads.Member(
            row=c,
            links=scope.links.get(c.id, []),
            main_stub=c.thread_kind == "subagent" and not scope.links.get(reads.main_id_of(c)),
        )
        for c in children
    ]
    connections = scope.connections
    figures = await figures_for(db, current_user, project, [member, *kids])
    activity = (
        None
        if stub
        else await _timeline.activity_for_session(
            db, current_user, project, main, thread=row.thread if is_subagent else None
        )
    )
    agent_time = (
        None
        if is_subagent or not scope.shows_own_work
        else await _agent_time.for_session(db, current_user, project, main)
    )
    labels = await _timeline.session_issue_labels(db, current_user, activity, agent_time.by_issue if agent_time else ())
    issue_keys = {iid: key for iid, (key, _subject) in labels.items()}
    visible = VisibleActivity.of(activity, labels)
    await _audit.log_resource_viewed(
        db,
        user_id=current_user.id,
        resource="agent_session",
        resource_key=str(row.id),
        resource_id=row.id,
        project_id=project.id,
        request=request,
        extra={"agent_session_ids": [c.id for c in connections]},
    )
    usage_total = 0
    if not is_subagent and scope.shows_own_work:
        # Every entry of the session, excluded ones too (its AI usage table); ``usage`` counts the counted ones.
        _entries, usage_total = await session_entries(db, current_user, main, limit=1, project=project)
    parent = await reads.parent_view(db, project, current_user, row)
    sources = await check_permission(current_user, project.id, Permission.VIEW_AI_USAGE, db)
    item = member_out(
        member,
        figures,
        parent_shown=parent is not None,
        parent_named=parent is not None and not parent.stub and not parent.main_stub,
        times=scope.times,
        match=match_of(c.match for c in connections),
        sources=sources,
    )
    data = item.model_dump(exclude={"children", "agent_time"})
    data["client_type"] = connections[0].client_type if connections else None
    data["tool_call_count"] = sum(c.tool_call_count for c in connections)
    data["child_count"] = child_total
    data["children_truncated"] = child_total > len(children)
    if agent_time is not None:
        time_out = session_agent_time_out(
            agent_time, issue_keys, visible.tool_seconds if visible is not None and visible.runs else None
        )
    else:
        # A subagent: its time "about" (the list's figure); nothing for a stub.
        about = item.agent_time
        time_out = SessionAgentTimeOut(**about.model_dump()) if about is not None else None
    return AgentSessionDetailOut(
        **data,
        children=[member_out(kid, figures, parent_named=not stub, sources=sources) for kid in kids],
        connections=[
            AgentSessionConnectionOut(
                id=c.id,
                client_type=c.client_type,
                client_name=c.client_name,
                client_version=c.client_version,
                match=c.match,
                started_at=c.started_at,
                last_activity_at=c.last_activity_at,
                ended_at=c.ended_at,
                tool_call_count=c.tool_call_count,
            )
            for c in connections
        ],
        days=await session_days(db, current_user, project, scope),
        parent=AgentSessionParentOut(id=parent.id, label=_parent_label(parent)) if parent is not None else None,
        usage_entry_count=usage_total,
        agent_time=time_out,
        work_activity=session_work_activity_out(activity, issue_keys),
    )


def _parent_label(parent: reads.ParentView) -> str | None:
    """A parent's client (with version), else its tool or client session id; ``None`` for a stub."""
    own = parent.own
    if own.client_name:
        return f"{own.client_name} {own.client_version}" if own.client_version else own.client_name
    return own.tool_slug or own.external_session_id or None


@router.get("/{session_id}/events/", response_model=PaginatedResponse[AgentSessionEventOut])
async def list_agent_session_events(
    project_key: str,
    session_id: int,
    request: Request,
    offset: int = Query(0, ge=0),
    limit: int = Query(EVENTS_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
    thread: str | None = Query(
        None,
        max_length=32,
        description=(
            "Only the steps of one thread: 'main', 'unassigned', or a subagent's session id. A subagent's"
            " events are always its own."
        ),
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> PaginatedResponse[AgentSessionEventOut]:
    """The session's MCP tool calls from the security audit log, over all its connections, newest first.

    Needs manage_project. Subagents share their parent's connection: each
    step is assigned to the thread whose reported timeline covers its time
    (``assigned_by: thread_time``), else it stays on the parent
    (``assigned_by: connection``); ``assigned_to`` is the session it is
    assigned to. A subagent's events are the steps assigned to it. Rows
    naming an issue the caller cannot see are left out. Rows in this project
    are listed, and the project-less rows of tools that act in no project
    (``whoami``, ``list_projects``, ``list_lookups``); the session's calls in
    other projects are not.
    """
    project, row = await _managed_session(db, project_key, session_id, current_user, request)
    # A stub's own steps (and those of a subagent's stub main row) are not shown: its windows are empty.
    source = await session_step_source(db, project, current_user, row)
    hidden = await reads.hidden_steps_clause(db, current_user)
    conditions = [project_rows_clause(project.id, PROJECT_FREE_TOOLS, None)]
    if hidden is not None:
        conditions.append(hidden)
    page = await steps_page(
        db,
        source.windows,
        source.client,
        conditions,
        visible=set(source.threads),
        thread_filter=source.filter_of(thread),
        offset=offset,
        limit=limit,
    )
    items = [step.row for step in page.steps]
    logins, keys = await _audit.names_for(db, items)
    return PaginatedResponse[AgentSessionEventOut](
        total_count=page.total,
        offset=offset,
        limit=limit,
        items=[
            AgentSessionEventOut.model_validate(step.row).model_copy(
                update={
                    "user_login": logins.get(step.row.user_id) if step.row.user_id is not None else None,
                    "project_key": keys.get(step.row.project_id) if step.row.project_id is not None else None,
                    "assigned_to": source.row_of(step.thread).id,
                    "assigned_by": BASIS_THREAD_TIME if step.assigned else BASIS_CONNECTION,
                }
            )
            for step in page.steps
        ],
    )
