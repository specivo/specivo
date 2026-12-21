"""MCP tool: the calling connection's own agent session, and the agent sessions of an issue or a project.

A client names its session with its own id (for example a Hermes
``session_id``) and its parent's, so AI usage and client events link to the
session by id. A connection without one is tied to its client session by
the issues it marked (``get`` shows how it is matched). The tool only ever touches the
agent sessions of the connection it is called on (``agent_session_id_var``),
and parents are resolved among the same account's sessions only.

A client that runs several sessions over one connection (subagents, gateway
chats) passes each one's id on ``set``: every client session gets a row of
its own on the connection, and the last one selected is the one later tool
calls on the connection are attributed to.

``list`` reads the agent sessions read model for project managers
(``manage_project``): the sessions that worked on an issue (the issue's
Agents tab) or a project's sessions with their subagents (the project's
session list). Rows are built by ``specivo.schemas.agent_session_views``, as
REST builds them, so the visibility rules are the same: hidden issues are left
out everywhere and a session seen only as the parent of visible work is an
outline. Every stored name goes through ``one_line``.
"""

from __future__ import annotations

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.mcp.client_context import agent_session_id_var, record_working_issue
from specivo.mcp.tools._common import _get_project, _issue_svc, _log_tool, _require_read_permission
from specivo.mcp.untrusted import one_line
from specivo.models.agent_session import AgentSession
from specivo.models.agent_work_session import (
    MATCH_DECLARED,
    MATCH_MARKS,
    MATCH_ORIGIN,
    AgentWorkSession,
    AgentWorkSessionConnection,
    AgentWorkSessionIssue,
)
from specivo.models.issue import Issue
from specivo.models.user import User
from specivo.schemas.agent_session import AgentSessionOut, IssueAgentMemberOut, IssueAgentSessionOut
from specivo.schemas.agent_session_views import issue_agent_session_out, tree_out
from specivo.schemas.money import MoneyOut
from specivo.services import agent_work_session_reads as reads
from specivo.services.agent_session_figures import figures_for
from specivo.services.agent_session_service import AgentSessionService, check_external_session_id
from specivo.services.agent_timeline_service import AgentTimelineService
from specivo.services.permission_service import Permission, check_permission
from specivo.services.security_audit_service import AuditEvent

#: The ops of the connection's own session and the lists (this module); ``trail`` is ``evidence_trail``'s.
SESSION_OPS = ("set", "get", "list")
AGENT_SESSION_OPS = (*SESSION_OPS, "trail")
#: Parents per page of op='list', by default and at most.
LIST_LIMIT = 10
LIST_LIMIT_MAX = 25
#: Subagents, members and issues named per parent before "(+N)".
NAMES_SHOWN = 5
#: Issues the ``get`` answer names at most.
GET_ISSUES_SHOWN = 20

_agent_session_svc = AgentSessionService()


async def _current(session: AsyncSession, user: User) -> AgentSession:
    agent_session_id = agent_session_id_var.get()
    agent_session = await session.get(AgentSession, agent_session_id) if agent_session_id is not None else None
    if agent_session is None or agent_session.user_id != user.id:
        raise NotFoundError("No agent session is tracked for this call")
    return agent_session


async def _issue_key(session: AsyncSession, issue_id: int | None) -> str:
    if issue_id is None:
        return "(none)"
    issue = await session.get(Issue, issue_id)
    return issue.display_key if issue is not None else "(none)"


async def _describe(session: AsyncSession, user: User, agent_session: AgentSession) -> str:
    client = one_line(" ".join(part for part in (agent_session.client_name, agent_session.client_version) if part))
    lines = [
        f"id: {agent_session.id}",
        f"client: {client or '(unknown)'}",
        f"client_type: {one_line(agent_session.client_type) or '(unknown)'}",
        f"external_session_id: {one_line(agent_session.external_session_id) or '(none)'}",
        f"parent_external_session_id: {one_line(agent_session.parent_external_session_id) or '(none)'}",
        f"parent_session_id: {agent_session.parent_session_id or '(not linked)'}",
        f"issue: {await _issue_key(session, agent_session.issue_id)}",
        f"started_at: {agent_session.started_at.isoformat()}",
        f"last_activity_at: {agent_session.last_activity_at.isoformat()}",
        *await _matched(session, user, agent_session),
    ]
    return "\n".join(lines)


async def _issues_of(session: AsyncSession, user: User, row_id: int) -> list[str]:
    """The keys of the issues agent session row *row_id* is linked to that *user* may see, newest first."""
    from specivo.services.issue_service import IssueService

    stmt = (
        select(Issue.project_key, Issue.sequence_number)
        .join(AgentWorkSessionIssue, AgentWorkSessionIssue.issue_id == Issue.id)
        .where(AgentWorkSessionIssue.work_session_id == row_id)
        .order_by(AgentWorkSessionIssue.last_at.desc(), Issue.id)
        .limit(GET_ISSUES_SHOWN + 1)
    )
    visible = await IssueService().visible_issues_clause(session, user)
    if visible is not None:
        stmt = stmt.where(visible)
    return [f"{key}-{number}" for key, number in (await session.execute(stmt)).all()]


_MATCH_LABELS = {
    MATCH_DECLARED: "session id declared",
    MATCH_MARKS: "matched by issue marks",
    MATCH_ORIGIN: "connection only (no client session matched yet)",
}


async def _matched(session: AsyncSession, user: User, agent_session: AgentSession) -> list[str]:
    """One ``matched:`` line per agent session row the connection is tied to, and how (one query)."""
    rows = (
        await session.execute(
            select(
                AgentWorkSession.id,
                AgentWorkSession.external_session_id,
                AgentWorkSessionConnection.match,
                AgentWorkSessionConnection.evidence,
            )
            .join(AgentWorkSession, AgentWorkSession.id == AgentWorkSessionConnection.work_session_id)
            .where(
                AgentWorkSessionConnection.agent_session_id == agent_session.id,
                AgentWorkSession.user_id == agent_session.user_id,
            )
            .order_by(AgentWorkSession.id)
        )
    ).all()
    if not rows:
        return ["matched: (none yet)", "agent session: (none yet)"]
    lines = []
    labels: dict[int, str] = {}
    for row_id, external, match, evidence in rows:
        label = _MATCH_LABELS.get(match, match)
        if match == MATCH_MARKS:
            label += f" ({evidence} {'mark' if evidence == 1 else 'marks'})"
        labels[row_id] = label
        target = f" -> client session {external}" if external else ""
        lines.append(f"matched: {label}{target} (agent session row {row_id})")
    # The session of the connection's own client session id, else the first it is tied to.
    chosen = next((r[0] for r in rows if r[1] and r[1] == agent_session.external_session_id), rows[0][0])
    lines.append(f"agent session: #{chosen} ({labels[chosen]})")
    keys = await _issues_of(session, user, chosen)
    more = " (+more)" if len(keys) > GET_ISSUES_SHOWN else ""
    lines.append(f"issues: {', '.join(keys[:GET_ISSUES_SHOWN]) or '(none)'}{more}")
    return lines


async def _agent_session(
    session: AsyncSession,
    user: User,
    op: str,
    external_session_id: str | None = None,
    parent_session_id: str | None = None,
    issue_ref: str | None = None,
    project_key: str | None = None,
    limit: int = LIST_LIMIT,
    offset: int = 0,
) -> str:
    """Read or set the calling connection's agent session, or list the agent sessions of an issue or a project.

    ``set`` with *external_session_id* first selects the connection's row of
    that client session, creating it when the connection has none
    (``AgentSessionService.select_for_client``), and makes it current for
    the rest of the call and for later calls on the connection. It then
    records the client's session id and its parent's (``None`` keeps a
    value) and, with *issue_ref*, the issue the session works on (an issue
    *user* cannot see is "not found"); an empty *issue_ref* clears the
    issue. It is audited when something changed.

    ``get`` returns the current session, or with *external_session_id* the
    connection's row of that client session; it is not audited, the data is
    the caller's own.

    ``list`` returns the sessions that worked on *issue_ref*, or with
    *project_key* the project's sessions (:func:`_list`).
    """
    if op not in SESSION_OPS:
        raise ValidationError(f"Unknown op '{op}': use one of {', '.join(AGENT_SESSION_OPS)}")
    if op == "list":
        return await _list(session, user, issue_ref, project_key, limit, offset)
    agent_session = await _current(session, user)
    if op == "get":
        if external_session_id is not None:
            check_external_session_id(external_session_id)
            found = await _agent_session_svc.find_on_connection(session, agent_session, external_session_id)
            if found is None:
                raise NotFoundError(f"No agent session with external_session_id '{external_session_id}' here")
            agent_session = found
        return await _describe(session, user, agent_session)
    return await _set(session, user, agent_session, external_session_id, parent_session_id, issue_ref)


# ---------------------------------------------------------------------------
# Listing the sessions of an issue or a project
# ---------------------------------------------------------------------------


async def _list(
    session: AsyncSession, user: User, issue_ref: str | None, project_key: str | None, limit: int, offset: int
) -> str:
    """The agent sessions of an issue (its Agents tab) or of a project (its session list), for managers.

    Needs ``manage_project`` in the project, and an agent's person too
    (``agent_read_guard``): a permission error otherwise, and "not found" for
    an issue the caller cannot see or a project they cannot reach (ADR-0004).
    Not audited, but for an agent's person refused: it reads what the web
    list and the Agents tab show.
    """
    if not 1 <= limit <= LIST_LIMIT_MAX:
        raise ValidationError(f"limit must be between 1 and {LIST_LIMIT_MAX}")
    if offset < 0:
        raise ValidationError("offset must not be negative")
    if issue_ref and project_key:
        raise ValidationError("op='list' takes issue_ref or project_key, not both")
    if issue_ref:
        issue = await _issue_svc.get_by_display_key(session, issue_ref, user)
        if issue.project_key is None:
            raise NotFoundError(f"Issue {issue_ref} not found")
        project = await _get_project(session, user, issue.project_key)
        await _require_read_permission(session, user, project.id, Permission.MANAGE_PROJECT)
        with_cost = await check_permission(user, project.id, Permission.VIEW_AI_USAGE, session)
        page = await AgentTimelineService().page(
            session, user, project, issue, offset=offset, limit=limit, with_cost=with_cost
        )
        blocks = [issue_agent_session_out(page, block) for block in page.blocks]
        return _issue_text(issue.display_key, page.total, page.offset, blocks)
    if not project_key:
        raise ValidationError("op='list' needs issue_ref (an issue's sessions) or project_key (a project's)")
    project = await _get_project(session, user, project_key)
    await _require_read_permission(session, user, project.id, Permission.MANAGE_PROJECT)
    tree_page = await reads.list_for_project(session, project, user, offset=offset, limit=limit)
    parent_ids = {m.row.parent_id for t in tree_page.trees for m in t.members if m.row.parent_id is not None}
    shown = await reads.visible_row_ids(session, project, user, parent_ids)
    figures = await figures_for(session, user, project, [m for t in tree_page.trees for m in t.members])
    sources = await check_permission(user, project.id, Permission.VIEW_AI_USAGE, session)
    items = [tree_out(tree, figures, shown, sources=sources) for tree in tree_page.trees]
    return _project_text(project.key, tree_page.total, offset, items)


def _when(moment: datetime | None) -> str:
    return moment.strftime("%Y-%m-%d %H:%M") if moment is not None else "-"


def _span(first: datetime | None, last: datetime | None) -> str:
    return f"{_when(first)} to {_when(last)}"


def _duration(seconds: int) -> str:
    """*seconds* as "45 s", "22 min" or "2 h 5 min"."""
    if seconds < 60:
        return f"{seconds} s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    return f"{hours} h {rest} min" if rest else f"{hours} h"


def _money(money: MoneyOut) -> str:
    try:
        amount = Decimal(money.amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return f"{money.amount} {money.currency}"
    return f"{amount} {money.currency}"


def _plural(count: int, word: str, words: str | None = None) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {words or word + 's'}"


def _named(names: list[str], total: int | None = None, sep: str = ", ") -> str:
    """At most :data:`NAMES_SHOWN` of *names*, then "(+N)" for the others of *total*."""
    total = len(names) if total is None else total
    shown = names[:NAMES_SHOWN]
    more = total - len(shown)
    return sep.join(shown) + (f" (+{more})" if more > 0 else "")


def _header(what: str, total: int, offset: int, count: int) -> str:
    if not count:
        return f"No agent sessions {what}." if not offset else f"No agent sessions {what} at offset {offset}."
    return f"Agent sessions {what}: {total} (showing {offset + 1}-{offset + count})"


def _client(item: AgentSessionOut | IssueAgentSessionOut) -> str:
    name = " ".join(part for part in (item.client_name, item.client_version) if part)
    if not name and isinstance(item, AgentSessionOut):
        name = item.tool or ""
    return one_line(name)


_BASIS_LABELS = {"declared": "session id declared", "marks": "matched by issue marks", "origin": "connection only"}


def _head(item: AgentSessionOut) -> str:
    """The first line of a parent: id, account, client, state and how it is known."""
    parts = [f"#{item.id} {one_line(item.account_login or '')}"]
    if item.identity is None:
        # Seen only as the parent of visible work: nothing of its own.
        return " · ".join([*parts, "parent session (outline only)", item.state or "idle"])
    parts.append(_client(item) or "unknown client")
    parts.append(item.state or "idle")
    if item.identity == "connection":
        parts.append("connection only")
    elif item.match is not None:
        parts.append(_BASIS_LABELS[item.match])
    elif item.identity == "reporter":
        parts.append("reporter only")
    elif item.identity == "declared":
        parts.append("waiting for the reporter")
    return " · ".join(parts)


def _steps(count: int, truncated: bool) -> str:
    return f"{count}{'+' if truncated else ''} Specivo {'step' if count == 1 and not truncated else 'steps'}"


def _figures(item: AgentSessionOut) -> str:
    """The second line of a parent: times, measured time, steps (of it and its listed children) and usage."""
    parts = [_span(item.started_at, item.last_activity_at)]
    if item.agent_time is not None:
        wall = item.agent_time.wall_seconds or 0
        parts.append(f"wall {_duration(wall)}, agent time {_duration(item.agent_time.active_seconds)}")
    counted = [m for m in (item, *item.children) if m.steps_basis not in (None, "none")]
    if counted:
        parts.append(_steps(sum(m.step_count for m in counted), any(m.steps_truncated for m in counted)))
    if item.usage is not None:
        spend = ", ".join(_money(m) for m in item.usage.spend)
        parts.append(_plural(item.usage.entries, "usage entry", "usage entries") + (f", {spend}" if spend else ""))
    return " · ".join(parts)


def _child_name(child: AgentSessionOut) -> str:
    if child.kind == "subagent":
        return one_line(child.agent_type or "") or f"subagent {one_line((child.thread or '')[:8])}".rstrip()
    return f"session {_client(child)}".rstrip()


def _child(child: AgentSessionOut) -> str:
    parts = [_child_name(child)]
    if child.depth is not None and child.depth > 1 and child.parent_id is not None:
        # A subagent another subagent started: named under it (the list is flat).
        parts[0] += f" (under #{child.parent_id})"
    keys = [one_line(i.issue_ref) for i in child.issues if i.issue_ref]
    if keys:
        parts[0] += " on " + ", ".join(keys[:2]) + (f" (+{len(keys) - 2})" if len(keys) > 2 else "")
    if child.agent_time is not None:
        seconds = child.agent_time.active_seconds
        parts.append(
            f"about {_duration(seconds)}" if child.agent_time.approximate else f"agent time {_duration(seconds)}"
        )
    if child.steps_basis not in (None, "none"):
        parts.append(_plural(child.step_count, "step"))
    if child.usage is not None and child.usage.breakdown:
        # Its share of the session's usage, not added to the session's total.
        cost = ", ".join(_money(m) for m in child.usage.spend)
        parts.append(f"{child.usage.tokens or 0} tokens" + (f" {cost}" if cost else "") + " (share of the session)")
    return ", ".join(parts)


def _project_text(project_key: str, total: int, offset: int, items: list[AgentSessionOut]) -> str:
    lines = [_header(f"in {project_key}", total, offset, len(items))]
    for item in items:
        lines += ["", _head(item), "  " + _figures(item)]
        keys: list[str] = []
        for member in (item, *item.children):
            keys += [ref for i in member.issues if (ref := one_line(i.issue_ref or "")) and ref not in keys]
        if keys:
            lines.append("  Issues: " + _named(keys))
        if item.child_count:
            names = [_child(c) for c in item.children]
            label = "Subagents" if all(c.kind == "subagent" for c in item.children) else "Subagents and sessions"
            lines.append(f"  {label} ({item.child_count}): " + _named(names, item.child_count, "; "))
    return "\n".join(lines)


def _member(member: IssueAgentMemberOut) -> str:
    if member.kind == "main":
        parts = ["main"]
    elif member.kind == "subagent":
        parts = [one_line(member.agent_type or "") or f"subagent {one_line((member.thread or '')[:8])}".rstrip()]
    else:
        parts = [f"session #{member.id}"]
    if member.thread_seconds is not None:
        parts.append(f"agent time {_duration(member.thread_seconds)}")
    elif member.about_seconds:
        parts.append(f"about {_duration(member.about_seconds)}")
    elif member.active_seconds is not None:
        parts.append(f"wall {_duration(member.wall_seconds or 0)}, agent time {_duration(member.active_seconds)}")
    parts.append(_plural(member.step_count, "step"))
    if member.tool_runs:
        work = [_plural(member.tool_runs, "tool run")]
        if member.files_changed:
            work.append(f"{member.files_changed} files changed")
        if member.test_runs:
            failed = f", {member.test_runs_failed} failed" if member.test_runs_failed else ""
            work.append(_plural(member.test_runs, "test run") + failed)
        parts.append(", ".join(work))
    return ", ".join(parts)


def _issue_text(issue_key: str, total: int, offset: int, blocks: list[IssueAgentSessionOut]) -> str:
    lines = [_header(f"on {issue_key}", total, offset, len(blocks))]
    for block in blocks:
        head = [f"#{block.session_id} {one_line(block.user_login)}"]
        if block.stub:
            head.append("parent session (outline only)")
        else:
            head.append(_client(block) or "unknown client")
        head.append(block.state)
        figures = [f"on the issue {_span(block.started_at, block.last_activity_at)}", _steps(block.tool_calls, False)]
        if block.cost is not None and block.cost.entries:
            cost = [_plural(block.cost.entries, "entry", "entries")]
            if block.cost.spend is not None:
                cost.append(_money(block.cost.spend))
            figures.append("cost on the issue " + ", ".join(cost) + (" (newest only)" if block.cost.truncated else ""))
        lines += ["", " · ".join(head), "  " + " · ".join(figures)]
        names = [_member(m) for m in block.members]
        lines.append(f"  Worked on it ({block.members_total}): " + _named(names, block.members_total, "; "))
        if block.other_members:
            lines.append(f"  Other members of the session: {block.other_members}")
    return "\n".join(lines)


async def _set(
    session: AsyncSession,
    user: User,
    agent_session: AgentSession,
    external_session_id: str | None,
    parent_session_id: str | None,
    issue_ref: str | None,
) -> str:
    if external_session_id is None and parent_session_id is None and issue_ref is None:
        raise ValidationError("Nothing to set: pass external_session_id, parent_session_id or issue_ref")
    if external_session_id is not None:
        check_external_session_id(external_session_id)
    if parent_session_id is not None:
        check_external_session_id(parent_session_id, "parent_session_id")
    clear_issue = issue_ref is not None and not issue_ref.strip()
    issue: Issue | None = None
    if issue_ref is not None and not clear_issue:
        # Resolved first, so a hidden issue refuses the whole call before anything is written.
        issue = await _issue_svc.get_by_display_key(session, issue_ref, user)

    target, changed = agent_session, False
    if external_session_id is not None:
        target, changed = await _agent_session_svc.select_for_client(
            session, agent_session.id, user, external_session_id
        )
    switched = target.id != agent_session.id
    # The rest of this call (the working issue, the audit row) belongs to the selected session.
    token = agent_session_id_var.set(target.id) if switched else None
    try:
        changed = (
            await _agent_session_svc.set_external(session, target.id, user, external_session_id, parent_session_id)
            or changed
        )
        if issue is not None and target.issue_id != issue.id:
            changed = await record_working_issue(session, user, issue) or changed
        cleared: Issue | None = None
        if clear_issue:
            old_issue_id = await _agent_session_svc.clear_issue(session, target.id, user)
            if old_issue_id is not None:
                cleared = await session.get(Issue, old_issue_id)
                changed = True

        await session.refresh(target)
        if not changed:
            head = "Agent session selected." if switched else "Agent session unchanged."
            return head + "\n" + await _describe(session, user, target)
        await _audit(session, user, target, issue, cleared, cleared=clear_issue)
        return "Agent session updated.\n" + await _describe(session, user, target)
    finally:
        if token is not None:
            agent_session_id_var.reset(token)


async def _audit(
    session: AsyncSession,
    user: User,
    target: AgentSession,
    issue: Issue | None,
    cleared_issue: Issue | None,
    *,
    cleared: bool,
) -> None:
    """Write the ``AGENT_SESSION_LINKED`` row of a change, in the project of the issue set or cleared."""
    details: dict[str, str | None] = {
        "external_session_id": target.external_session_id,
        "parent_external_session_id": target.parent_external_session_id,
        "issue": issue.display_key if issue is not None else None,
    }
    if cleared:
        details["issue_cleared"] = cleared_issue.display_key if cleared_issue is not None else None
    changed_in = issue if issue is not None else cleared_issue
    await _log_tool(
        session,
        user,
        AuditEvent.AGENT_SESSION_LINKED,
        "agent_session",
        details,
        project_id=changed_in.project_id if changed_in is not None else None,
    )
