"""AgentTimelineService.activity_for: the reporter's work activity of a block's members on the issue.

On the timeline world (``tests/integration/agent_timeline_world.py``): the
block of ``pub`` is the tree of ``ws_root`` with its child session
``ws_live`` (usage on ``pub`` by client session id); ``ws_hidden`` is a
"connection only" session on ``priv``. The read model is rebuilt after new
activity rows, as the ingest does, so new subagent threads become members.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.services.agent_timeline_service import AgentTimelineService
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import UserFactory
from tests.integration.agent_activity_world import activity, entry_of, span
from tests.integration.agent_session_world import _usage
from tests.integration.agent_timeline_world import TimelineWorld, build_timeline_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_svc = AgentTimelineService()


@pytest_asyncio.fixture
async def world(db_session: AsyncSession):
    clear_role_cache(db_session)
    yield await build_timeline_world(db_session, "ATA")
    clear_role_cache(db_session)


async def _page(db: AsyncSession, user, w, issue, sub: bool = False):
    from specivo.services.agent_work_session_service import AgentWorkSessionService

    await AgentWorkSessionService().rebuild(db, w.agent.id, w.live.external_session_id)
    await db.commit()
    return await _svc.page(db, user, w.p, issue, include_subtree=sub, with_cost=False)


async def test_block_without_activity_has_none(db_session: AsyncSession, world: TimelineWorld) -> None:
    w = world.w
    page = await _page(db_session, w.manager, w, w.pub)
    assert len(page.blocks) == 1
    assert page.activities == {}


async def test_rows_join_the_block_by_client_session_id(db_session: AsyncSession, world: TimelineWorld) -> None:
    w = world.w
    live = await entry_of(db_session, "ata-live")
    yesterday = live.usage_date - timedelta(days=1)
    db_session.add_all(
        [
            activity(
                live,
                files_changed=2,
                lines_added=30,
                lines_removed=4,
                test_runs=3,
                test_runs_failed=1,
                subagents_spawned=1,
                categories={"edit": {"count": 4, "seconds": 120}, "test": {"count": 3, "seconds": 60}},
                timeline=[span(50, 40, "edit"), span(30, 20, "test")],
            ),
            activity(live, usage_date=yesterday, files_changed=1, lines_added=5),
            activity(
                live,
                thread="sub1",
                thread_kind="subagent",
                categories={"read": {"count": 7, "seconds": 30}},
                timeline=[span(45, 35, "read")],
            ),
        ]
    )
    await db_session.commit()
    page = await _page(db_session, w.manager, w, w.pub)
    [block] = page.blocks
    act = page.activities[block.id]
    totals = act.totals
    assert totals.rows == 3
    assert {c.category: (c.count, c.seconds) for c in totals.categories} == {
        "read": (7, 30),
        "edit": (8, 240),
        "test": (3, 60),
    }
    assert (totals.lines_added, totals.lines_removed, totals.test_runs, totals.test_runs_failed) == (35, 4, 3, 1)
    # Several rows without file names: a sum of edits by day and thread, not distinct files.
    assert totals.files_changed == 3
    assert totals.files_distinct is False
    main, subagent = act.threads
    assert (main.thread_kind, main.thread) == ("main", None)
    assert [d.usage_date for d in main.days] == [yesterday, live.usage_date]
    assert subagent.thread_kind == "subagent"
    assert [s.category for s in act.timeline] == ["edit", "read", "test"]
    # The axis covers the block's work on the issue and every span.
    assert act.axis_start <= act.timeline[0].start
    assert act.axis_end >= act.timeline[-1].end


async def test_rows_of_usage_without_a_session_id_join_no_block(db_session: AsyncSession, world: TimelineWorld) -> None:
    w = world.w
    from sqlalchemy import select

    from specivo.models.ai_usage_entry import AiUsageEntry

    entry = (
        await db_session.execute(
            select(AiUsageEntry).where(AiUsageEntry.issue_id == w.priv.id, AiUsageEntry.external_session_id.is_(None))
        )
    ).scalar_one()
    db_session.add(activity(entry, lines_added=9))
    await db_session.commit()
    page = await _page(db_session, w.manager, w, w.priv)
    # No time overlap: the session whose time covers the entry gets neither its activity nor its cost.
    assert all(block.id not in page.activities for block in page.blocks)
    assert all(block.id not in (page.costs or {}) for block in page.blocks)


async def test_excluded_entries_leave_their_activity_out(db_session: AsyncSession, world: TimelineWorld) -> None:
    w = world.w
    excluded = await entry_of(db_session, "ata-live", excluded=True)
    db_session.add(activity(excluded, lines_added=99))
    await db_session.commit()
    page = await _page(db_session, w.manager, w, w.pub)
    assert page.activities == {}


async def test_reader_with_own_visibility_sees_no_agent_activity(
    db_session: AsyncSession, world: TimelineWorld
) -> None:
    t, w = world, world.w
    db_session.add(activity(await entry_of(db_session, "ata-live"), lines_added=3))
    await db_session.commit()
    page = await _page(db_session, t.dev, w, w.pub)
    # The block is shown (manage_project), its activity is not: the entries are the agent's.
    assert len(page.blocks) == 1
    assert page.activities == {}


async def test_rows_of_a_hidden_sub_issue_do_not_count(db_session: AsyncSession, world: TimelineWorld) -> None:
    t, w = world, world.w
    role = Role(
        name="ATA AllUsage",
        permissions=["view_issues", "manage_project", "view_ai_usage"],
        builtin=0,
        issues_visibility="default",
        ai_usage_visibility="all",
    )
    lead = UserFactory.build(login="ata_lead_all", status="active")
    db_session.add_all([role, lead])
    await db_session.flush()
    member = Member(user_id=lead.id, project_id=w.p.id)
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=role.id))
    on_child = _usage(w.agent, w.p, t.child_issue, "0.10", external_session_id="ata-live")
    db_session.add(on_child)
    await db_session.flush()
    db_session.add_all(
        [
            activity(await entry_of(db_session, "ata-live"), lines_added=1),
            activity(on_child, thread="t-child", lines_added=100),
        ]
    )
    await db_session.commit()
    clear_role_cache(db_session)

    manager_page = await _page(db_session, w.manager, w, w.pub, sub=True)
    assert manager_page.activities[manager_page.blocks[0].id].totals.lines_added == 101
    # Without the sub-issues, only the rows anchored on the issue itself.
    page = await _page(db_session, w.manager, w, w.pub)
    assert page.activities[page.blocks[0].id].totals.lines_added == 1
    lead_page = await _page(db_session, lead, w, w.pub, sub=True)
    assert lead_page.activities[lead_page.blocks[0].id].totals.lines_added == 1


async def test_rows_past_the_bound_mark_the_block_truncated(
    db_session: AsyncSession, world: TimelineWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    import specivo.services.agent_timeline_service as timeline_module

    w = world.w
    live = await entry_of(db_session, "ata-live")
    db_session.add_all(
        [activity(live, lines_added=1), activity(live, thread="t2", thread_kind="subagent", lines_added=2)]
    )
    await db_session.commit()
    page = await _page(db_session, w.manager, w, w.pub)
    act = page.activities[page.blocks[0].id]
    assert (act.totals.rows, act.truncated) == (2, False)

    monkeypatch.setattr(timeline_module, "MAX_ACTIVITY_ROWS", 1)
    page = await _page(db_session, w.manager, w, w.pub)
    act = page.activities[page.blocks[0].id]
    assert (act.totals.rows, act.truncated) == (1, True)
