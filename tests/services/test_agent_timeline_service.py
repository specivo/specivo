"""AgentTimelineService: an issue's agent session blocks from the read model's issue links.

The world (``tests/integration/issue_agents_world.py``): on issue ``a`` the
client session ``big`` (main thread and subagents ``s0``, ``s1``; ``s2`` on
``b``, ``s3`` on the private sub-issue ``secret``, ``s4`` on the sub-issue
``c``), the session ``other`` (``touched`` only), ``hidden_parent`` (its main
thread on ``secret``, its subagent on ``a``) and the "connection only"
session ``conn``.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.services.agent_timeline_service import AgentTimelineService
from specivo.services.permission_service import clear_role_cache
from tests.integration.agent_tree_world import build_tree_world, client_session, thread_id
from tests.integration.issue_agents_world import IssueAgentsWorld, build_issue_agents_world, step, window

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_svc = AgentTimelineService()


@pytest_asyncio.fixture
async def world(db_session: AsyncSession):
    clear_role_cache(db_session)
    yield await build_issue_agents_world(db_session, "ATS")
    clear_role_cache(db_session)


def _members(block) -> set[int]:
    return {member.id for member in block.members}


async def test_blocks_come_from_the_worked_links(db_session: AsyncSession, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    page = await _svc.page(db_session, tw.manager, tw.p, w.a)
    by_root = {block.id: block for block in page.blocks}
    # big, the hidden parent's tree and the connection only session; not "other" (touched only).
    assert set(by_root) == {w.big.main.id, w.hidden_parent.main.id, w.conn.id}
    assert page.total == 3
    assert _members(by_root[w.big.main.id]) == {w.big.main.id, w.sub(0).id, w.sub(1).id}
    # The root is listed first.
    assert by_root[w.big.main.id].members[0].id == w.big.main.id
    assert by_root[w.big.main.id].members[0].kind == "main"
    assert {m.kind for m in by_root[w.big.main.id].members[1:]} == {"subagent"}
    # Other members: s2, s3 (the manager sees the private issue) and s4.
    assert by_root[w.big.main.id].other_members == 3
    assert _members(by_root[w.hidden_parent.main.id]) == {w.hidden_parent.subagents[thread_id(10)].id}
    assert _members(by_root[w.conn.id]) == {w.conn.id}


async def test_each_issue_lists_only_the_members_that_worked_there(db_session: AsyncSession) -> None:
    """15 issues, 30 subagents (two per issue), the main thread on all: each issue's tab has exactly its own."""
    clear_role_cache(db_session)
    tw = await build_tree_world(db_session, "ATF", issues=16)
    issues = tw.issues[:15]
    built = await client_session(
        db_session, tw, "atf-big", main_issues=issues, subagents=[(thread_id(n), issues[n % 15]) for n in range(30)]
    )
    for n, issue in enumerate(issues):
        page = await _svc.page(db_session, tw.manager, tw.p, issue, with_cost=False)
        [block] = page.blocks
        expected = {built.main.id, built.subagents[thread_id(n)].id, built.subagents[thread_id(n + 15)].id}
        assert _members(block) == expected, issue.display_key
        assert block.other_members == 28


async def test_the_cost_is_the_usage_on_this_issue(db_session: AsyncSession, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    page = await _svc.page(db_session, tw.manager, tw.p, w.a)
    cost = page.costs[w.big.main.id]  # type: ignore[index]
    # big has one entry (0.25) per issue it names: only the one on a counts, not b's, c's or secret's.
    assert cost.entries == 1
    assert cost.marginal is not None and cost.marginal.total.amount == Decimal("0.25")
    # The AI usage tab's total for that client session on a.
    on_a = await db_session.scalar(
        select(func.sum(AiUsageEntry.marginal_amount)).where(
            AiUsageEntry.issue_id == w.a.id, AiUsageEntry.external_session_id == w.big.main.external_session_id
        )
    )
    assert cost.marginal.total.amount == on_a
    # With the sub-issues: a, c and the private secret for the manager.
    page = await _svc.page(db_session, tw.manager, tw.p, w.a, include_subtree=True)
    assert page.costs[w.big.main.id].entries == 3  # type: ignore[index]
    page = await _svc.page(db_session, tw.lead, tw.p, w.a, include_subtree=True)
    assert page.costs[w.big.main.id].entries == 2  # type: ignore[index]


async def test_a_hidden_sub_issue_adds_no_member_and_no_count(
    db_session: AsyncSession, world: IssueAgentsWorld
) -> None:
    w, tw = world, world.tw
    manager = await _svc.page(db_session, tw.manager, tw.p, w.a, include_subtree=True)
    big = next(b for b in manager.blocks if b.id == w.big.main.id)
    assert _members(big) == {w.big.main.id, w.sub(0).id, w.sub(1).id, w.sub(3).id, w.sub(4).id}
    assert big.other_members == 1  # s2 on b
    lead = await _svc.page(db_session, tw.lead, tw.p, w.a, include_subtree=True)
    big = next(b for b in lead.blocks if b.id == w.big.main.id)
    assert _members(big) == {w.big.main.id, w.sub(0).id, w.sub(1).id, w.sub(4).id}
    assert big.other_members == 1  # s2; s3 worked on the private issue only


async def test_a_stub_root_shows_nothing_of_its_own(db_session: AsyncSession, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    page = await _svc.page(db_session, tw.lead, tw.p, w.a)
    block = next(b for b in page.blocks if b.id == w.hidden_parent.main.id)
    assert block.stub is True
    assert block.own.client_name is None and block.own.external_session_id is None and block.own.tool_slug is None
    assert block.ended_at is None
    [member] = block.members
    assert member.main_stub is True
    assert member.own.external_session_id is None and member.own.agent_type == "otter-scout"
    # No connection, steps or usage of the stub's client session; its own thread work stays.
    assert block.window_ids == [] and block.client_types == []
    assert page.steps[block.id].rows == []
    assert block.id not in (page.costs or {})
    assert member.thread_key in page.work
    # The manager sees the parent's own fields.
    page = await _svc.page(db_session, tw.manager, tw.p, w.a)
    block = next(b for b in page.blocks if b.id == w.hidden_parent.main.id)
    assert block.stub is False and block.own.external_session_id == w.hidden_parent.main.external_session_id


async def test_steps_name_this_issue_or_none(db_session: AsyncSession, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    page = await _svc.page(db_session, tw.manager, tw.p, w.a, include_subtree=False)
    tools = {row.details["tool"] for row in page.steps[w.big.main.id].rows}
    # Not b's, not c's (no sub-issues), not Q's.
    assert tools == {"update_a", "whoami_like", "link_a_secret"}
    assert page.counters[w.big.main.id].tool_calls == 3
    lead = await _svc.page(db_session, tw.lead, tw.p, w.a, include_subtree=True)
    tools = {row.details["tool"] for row in lead.steps[w.big.main.id].rows}
    # The lead: c's step joins with the sub-issues; the step naming the private issue never shows.
    assert tools == {"update_a", "whoami_like", "update_c"}
    assert lead.steps[w.big.main.id].total == 3


async def test_a_connection_only_session_is_listed_with_its_steps(
    db_session: AsyncSession, world: IssueAgentsWorld
) -> None:
    w, tw = world, world.tw
    page = await _svc.page(db_session, tw.manager, tw.p, w.a)
    block = next(b for b in page.blocks if b.id == w.conn.id)
    assert block.window_ids == [w.conn_window.id]
    assert [row.details["tool"] for row in page.steps[block.id].rows] == ["conn_update_a"]
    assert block.id not in (page.costs or {})


async def test_the_count_is_the_number_of_blocks(db_session: AsyncSession, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    for user in (tw.manager, tw.lead):
        for issue in (w.a, w.b, w.c, tw.q_issue):
            count = await db_session.scalar(select(await _svc.block_count(db_session, user, tw.p, issue)))
            page = await _svc.page(db_session, user, tw.p, issue, include_subtree=True)
            assert count == page.total == len(page.blocks), (user.login, issue.display_key)
    assert await db_session.scalar(select(await _svc.block_count(db_session, tw.manager, tw.p, tw.q_issue))) == 0


async def test_paging_settles_on_the_last_page(db_session: AsyncSession, world: IssueAgentsWorld) -> None:
    w, tw = world, world.tw
    page = await _svc.page(db_session, tw.manager, tw.p, w.a, offset=40, limit=2)
    assert page.offset == 2 and page.total == 3 and len(page.blocks) == 1
    first = await _svc.page(db_session, tw.manager, tw.p, w.a, limit=2)
    assert [b.id for b in first.blocks] + [b.id for b in page.blocks] == [
        b.id for b in (await _svc.page(db_session, tw.manager, tw.p, w.a)).blocks
    ]


async def test_queries_do_not_grow_with_sessions_or_subagents(db_session: AsyncSession) -> None:
    """A page with one session of one subagent and one with 20 sessions of 40 subagents run the same queries."""
    clear_role_cache(db_session)
    small = await build_tree_world(db_session, "ATQ", issues=2)
    conn = await window(db_session, small, "atq-one", "atq-cli")
    step(db_session, conn, small.p, "atq_step", 3, issue_ref=small.issues[0].display_key)
    await client_session(
        db_session, small, "atq-one", main_issues=[small.issues[0]], subagents=[(thread_id(0), small.issues[0])]
    )
    big = await build_tree_world(db_session, "ATR", issues=2)
    for n in range(20):
        conn = await window(db_session, big, f"atr-{n}", f"atr-cli-{n}")
        for k in range(3):
            step(db_session, conn, big.p, f"atr_step_{k}", 3 + k, issue_ref=big.issues[0].display_key)
        await client_session(
            db_session,
            big,
            f"atr-{n}",
            main_issues=[big.issues[0]],
            subagents=[(thread_id(100 * n + k), big.issues[0]) for k in range(40 if n == 0 else 2)],
        )

    async def count(tw) -> int:
        statements: list[str] = []

        def record(_conn, _cursor, statement, *_args) -> None:
            statements.append(statement)

        engine = db_session.bind.sync_engine  # type: ignore[union-attr]
        event.listen(engine, "before_cursor_execute", record)
        try:
            page = await _svc.page(db_session, tw.manager, tw.p, tw.issues[0])
        finally:
            event.remove(engine, "before_cursor_execute", record)
        assert page.blocks and all(page.steps[b.id].rows for b in page.blocks)
        return len(statements)

    await count(small)  # warm the role and settings caches
    await count(big)
    assert await count(small) == await count(big)
