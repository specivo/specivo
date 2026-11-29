"""Agent session rows as REST returns them, built from the read model's shapes.

The REST list and detail and the MCP list all build their rows here, so they
show the same fields under the same visibility rules
(``agent_work_session_reads.own_fields``): a stub (a row without a visible
link of its own) returns none of its own fields, and a subagent of a stub
main row none of what it shares with that row.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import TYPE_CHECKING, Literal, cast

from specivo.schemas.agent_session import (
    AgentSessionCostOut,
    AgentSessionIssueOut,
    AgentSessionOut,
    AgentSessionTimeOut,
    AgentSessionUsageOut,
    AgentSessionWorkOut,
    IssueAgentMemberOut,
    IssueAgentSessionOut,
    work_activity_out,
)
from specivo.schemas.money import MoneyOut
from specivo.services import agent_work_session_reads as reads
from specivo.services.agent_session_figures import SessionFigures

if TYPE_CHECKING:
    from specivo.services.agent_timeline_service import AgentBlock, AgentPage, IssueMember

#: How connections were tied to a session, the strongest first.
MATCH_ORDER: tuple[str, ...] = ("declared", "marks", "origin")

Match = Literal["declared", "marks", "origin"]
Basis = Literal["thread_time", "connection", "none"]
Via = Literal["usage", "activity", "mark", "steps"]


def match_of(matches: Iterable[str]) -> Match | None:
    """The strongest of *matches* (``declared``, ``marks``, ``origin``); ``None`` without one."""
    found = set(matches)
    return next((cast(Match, m) for m in MATCH_ORDER if m in found), None)


def issues_out(
    member: reads.Member, *, main_stub: bool | None = None, sources: bool = True
) -> list[AgentSessionIssueOut]:
    """*member*'s visible links, the newest first and the project-level one last.

    *sources* false leaves ``usage`` and ``activity`` out of ``via``: a caller
    who may not read the session's AI usage does not learn that it exists.
    """
    main_stub = member.main_stub if main_stub is None else main_stub
    out = []
    for link in sorted(member.links, key=lambda link: (link.issue_id is None, -link.last_at.timestamp())):
        # A subagent of a stub main row shows none of the steps of that row's connections.
        steps = 0 if main_stub else link.step_count
        via = [cast(Via, v) for v in link.via if sources or v == "mark"]
        if steps:
            via.append("steps")
        out.append(
            AgentSessionIssueOut(
                issue_id=link.issue_id,
                issue_ref=link.issue_key or None,
                subject=link.subject or None,
                role="worked" if link.role == "worked" else "touched",
                step_count=steps,
                via=via,
            )
        )
    return out


def time_out(member: reads.Member, figures: SessionFigures) -> AgentSessionTimeOut | None:
    """A subagent's thread time (exact or "about"), or a session's measured time; ``None`` without (and for a stub)."""
    if member.is_subagent:
        found = figures.thread_time(member)
        if found is None:
            return None
        seconds, approximate = found
        return AgentSessionTimeOut(active_seconds=seconds, approximate=approximate)
    totals = figures.measured_of(member)
    if totals is None:
        return None
    return AgentSessionTimeOut(
        wall_seconds=totals.wall_seconds,
        active_seconds=totals.active_seconds,
        measured_entries=totals.measured_entries,
        unmeasured_entries=totals.unmeasured_entries,
    )


def usage_out(member: reads.Member, figures: SessionFigures) -> AgentSessionUsageOut | None:
    """A session's usage totals, or a subagent's breakdown of them; ``None`` without (and for a stub)."""
    if member.is_subagent:
        part = figures.usage_breakdown_of(member)
        if part is None:
            return None
        return AgentSessionUsageOut(
            entries=0,
            tokens=part.tokens,
            spend=[MoneyOut.from_money(m) for m in part.spend],
            api_equivalent=[MoneyOut.from_money(m) for m in part.api_equivalent],
            breakdown=True,
        )
    usage = figures.usage_of(member)
    if usage is None or not usage.entries:
        return None
    return AgentSessionUsageOut(entries=usage.entries, spend=[MoneyOut.from_money(m) for m in usage.spend])


def work_out(member: reads.Member, figures: SessionFigures) -> AgentSessionWorkOut | None:
    work = figures.work_of(member)
    if work is None:
        return None
    return AgentSessionWorkOut(
        tool_runs=work.runs,
        files_changed=work.files_changed,
        test_runs=work.test_runs,
        test_runs_failed=work.test_runs_failed,
        truncated=work.truncated,
    )


def member_out(
    member: reads.Member,
    figures: SessionFigures,
    *,
    login: str | None = None,
    parent_shown: bool = True,
    parent_named: bool = True,
    times: tuple[datetime | None, datetime | None] | None = None,
    match: Match | None = None,
    sources: bool = True,
) -> AgentSessionOut:
    """*member* as the API shows it.

    A row without a visible link of its own (a parent shown only so its
    visible children have a place) keeps its client session id, client,
    tool, agent type, identity, match, basis and figures to itself, and takes
    *times* (its visible descendants') instead of its own. *parent_shown*:
    the caller may open the parent; *parent_named*: the parent has a visible
    link of its own, so its client session id may be shown. A subagent of a
    stub main row also keeps to itself what it shares with that row: client,
    client session id, identity, end, steps. *sources*: see :func:`issues_out`.
    """
    row = member.row
    stub = not member.links
    # A subagent shares its client session id with its main row: hidden when that is a stub. Its parent is the
    # main row unless another subagent started it; then ``member.main_stub`` alone says whether the main row is one.
    under_main = member.row.parent_id == reads.main_id_of(member.row)
    main_stub = member.main_stub or (member.is_subagent and under_main and not parent_named)
    own = reads.own_fields(row, stub=stub, main_stub=main_stub)
    worked = [link for link in member.issue_links() if link.role == "worked"]
    # A stub never falls back to its own times: its visible descendants', or none.
    started, last = (times or (None, None)) if stub else (member.started_at, member.last_activity_at)
    steps_hidden = stub or main_stub
    # A subagent's end is its main row's: not shown, nor the state it decides, when that row is a stub.
    shared_hidden = stub or (main_stub and member.is_subagent)
    state = member.state_ignoring_end() if shared_hidden else member.state()
    return AgentSessionOut(
        id=row.id,
        kind="subagent" if member.is_subagent else "main",
        identity=None if shared_hidden else row.identity,
        user_id=row.user_id,
        account_login=login,
        tool=own.tool_slug,
        client_name=own.client_name,
        client_version=own.client_version,
        external_session_id=own.external_session_id,
        thread=own.thread,
        agent_type=own.agent_type,
        parent_id=row.parent_id if parent_shown else None,
        parent_external_session_id=own.parent_external_session_id if parent_shown and parent_named else None,
        match=None if stub or member.is_subagent else match,
        state=cast(Literal["running", "completed", "idle"], state),
        started_at=started,
        last_activity_at=last,
        ended_at=None if shared_hidden else row.ended_at,
        step_count=0 if main_stub else member.step_count,
        steps_truncated=row.steps_truncated and not steps_hidden,
        steps_basis=None if steps_hidden else cast(Basis, row.steps_basis),
        issue_id=worked[0].issue_id if worked else None,
        issues=issues_out(member, main_stub=main_stub, sources=sources),
        agent_time=time_out(member, figures),
        usage=usage_out(member, figures),
        work=work_out(member, figures),
    )


def tree_out(
    tree: reads.Tree, figures: SessionFigures, shown: set[int], *, children: bool = True, sources: bool = True
) -> AgentSessionOut:
    """A parent of the list with its children (none with *children* false; ``child_count`` stays).

    *shown*: the parent ids the caller may open (``reads.visible_row_ids``); *sources*: see :func:`issues_out`.
    """
    named = {m.id for m in tree.members if m.links}
    item = member_out(
        tree.root,
        figures,
        login=tree.account.login,
        parent_shown=tree.root.row.parent_id in shown,
        parent_named=False,
        times=(tree.started_at, tree.last_activity_at),
        match=match_of(tree.matches),
        sources=sources,
    )
    item.state = cast(Literal["running", "completed", "idle"], tree.state())
    if not tree.stub:
        item.client_type = tree.client_type
    # Counted on the session's page only: the connections' live counters include hidden work.
    item.tool_call_count = None
    item.child_count = tree.child_total
    item.children_truncated = tree.child_total > len(tree.children)
    if children:
        item.children = []
        for child in tree.children:
            out = member_out(
                child,
                figures,
                login=tree.account.login,
                parent_shown=child.row.parent_id in shown,
                parent_named=child.row.parent_id in named,
                sources=sources,
            )
            out.depth = child.depth
            item.children.append(out)
    return item


# ---------------------------------------------------------------------------
# An issue's agent sessions (the Agents tab's blocks)
# ---------------------------------------------------------------------------


def issue_member_out(page: AgentPage, member: IssueMember) -> IssueAgentMemberOut:
    own = member.own
    thread_key = member.thread_key
    work = page.work.get(thread_key) if thread_key is not None else None
    client_key = member.client_key
    measured = page.measured.get(client_key) if client_key is not None and member.kind != "subagent" else None
    return IssueAgentMemberOut(
        id=member.id,
        kind=member.kind,
        agent_type=own.agent_type,
        thread=own.thread,
        state=member.state(),
        first_at=member.first_at,
        last_at=member.last_at,
        step_count=member.step_count,
        wall_seconds=measured.wall_seconds if measured is not None and measured.measured else None,
        active_seconds=measured.active_seconds if measured is not None and measured.measured else None,
        about_seconds=work.span_seconds
        if work is not None and member.kind == "subagent" and work.active_seconds is None
        else None,
        thread_seconds=work.active_seconds if work is not None and member.kind == "subagent" else None,
        tool_runs=work.runs if work is not None and work.rows else None,
        files_changed=work.files_changed if work is not None and work.rows else None,
        test_runs=work.test_runs if work is not None and work.rows else None,
        test_runs_failed=work.test_runs_failed if work is not None and work.rows else None,
    )


def issue_agent_session_out(page: AgentPage, block: AgentBlock) -> IssueAgentSessionOut:
    """One block of an issue's agent sessions as the REST list returns it (the session page's visibility rules)."""
    counters = page.counters.get(block.id)
    own = block.own
    cost = (page.costs or {}).get(block.id)
    cost_out = None
    if cost is not None:
        spend = cost.marginal.total if cost.marginal is not None else None
        api = cost.api_equivalent.total if cost.api_equivalent is not None else None
        cost_out = AgentSessionCostOut(
            entries=cost.entries,
            tokens=cost.tokens,
            currency=cost.currency,
            spend=MoneyOut.from_money(spend) if spend is not None else None,
            api_equivalent=MoneyOut.from_money(api) if api is not None else None,
            profiles=cost.profiles,
            unattended=cost.unattended,
            truncated=cost.truncated,
        )
    return IssueAgentSessionOut(
        id=block.id,
        session_id=block.id,
        stub=block.stub,
        session_ids=sorted(block.window_ids),
        user_id=block.root.user_id,
        user_login=block.account.login,
        service_account=block.account.is_service_account,
        client_name=own.client_name,
        client_version=own.client_version,
        client_types=sorted(block.client_types),
        external_session_id=own.external_session_id,
        started_at=block.first_at,
        last_activity_at=block.last_at,
        ended_at=block.ended_at,
        state=block.state(counters),
        tool_calls=counters.tool_calls if counters else 0,
        approvals_requested=counters.approvals_requested if counters else 0,
        approvals_resolved=counters.approvals_resolved if counters else {},
        children=[m.id for m in block.members if not m.is_root],
        members=[issue_member_out(page, m) for m in block.members],
        members_total=block.member_total,
        other_members=block.other_members,
        cost=cost_out,
        work_activity=work_activity_out(page.activities.get(block.id)),
    )


__all__ = [
    "issue_agent_session_out",
    "issue_member_out",
    "MATCH_ORDER",
    "issues_out",
    "match_of",
    "member_out",
    "tree_out",
    "time_out",
    "usage_out",
    "work_out",
]
