"""AgentTimelineService.activity_for_session: the reporter's work activity of one session, split by issue.

On the timeline world (``tests/integration/agent_timeline_world.py``): the
session ``live`` has usage on ``pub`` matched by client session id, the
session ``hidden`` has usage on ``priv`` matched by time overlap.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.ai_usage_entry import AiUsageEntry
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
    yield await build_timeline_world(db_session, "ASA")
    clear_role_cache(db_session)


async def test_session_without_activity_has_none(db_session: AsyncSession, world: TimelineWorld) -> None:
    w = world.w
    assert await _svc.activity_for_session(db_session, w.manager, w.p, w.live) is None


async def test_same_numbers_as_the_issue_block(db_session: AsyncSession, world: TimelineWorld) -> None:
    w = world.w
    live = await entry_of(db_session, "asa-live")
    db_session.add_all(
        [
            activity(
                live,
                files_changed=2,
                lines_added=30,
                test_runs=3,
                test_runs_failed=1,
                categories={"edit": {"count": 4, "seconds": 120}, "test": {"count": 3, "seconds": 60}},
                timeline=[span(50, 40, "edit"), span(30, 20, "test")],
            ),
            activity(live, usage_date=live.usage_date - timedelta(days=1), files_changed=1, lines_added=5),
            activity(live, thread="sub1", thread_kind="subagent", categories={"read": {"count": 7, "seconds": 30}}),
        ]
    )
    await db_session.commit()
    from specivo.services.agent_work_session_service import AgentWorkSessionService

    # The ingest rebuilds the read model: the new subagent thread becomes a member on the issue.
    await AgentWorkSessionService().rebuild(db_session, w.agent.id, "asa-live")
    await db_session.commit()
    page = await _svc.page(db_session, w.manager, w.p, w.pub, with_cost=False)
    block = page.activities[page.blocks[0].id]
    mine = await _svc.activity_for_session(db_session, w.manager, w.p, w.live)
    assert mine is not None
    assert mine.totals == block.totals
    assert [(t.thread, t.totals) for t in mine.threads] == [(t.thread, t.totals) for t in block.threads]
    assert mine.timeline == block.timeline
    # One issue: the split has one part, the whole.
    [part] = mine.issues
    assert (part.issue_id, part.totals) == (w.pub.id, mine.totals)


async def test_activity_of_usage_without_a_session_id_belongs_to_no_session(
    db_session: AsyncSession, world: TimelineWorld
) -> None:
    w = world.w
    entry = (
        await db_session.execute(
            select(AiUsageEntry).where(AiUsageEntry.issue_id == w.priv.id, AiUsageEntry.external_session_id.is_(None))
        )
    ).scalar_one()
    db_session.add(activity(entry, lines_added=9))
    await db_session.commit()
    # Not the session without a client session id whose time covers it (no time overlap), nor any other.
    assert await _svc.activity_for_session(db_session, w.manager, w.p, w.hidden) is None
    assert await _svc.activity_for_session(db_session, w.manager, w.p, w.live) is None


async def test_split_by_issue_most_time_first(db_session: AsyncSession, world: TimelineWorld) -> None:
    w = world.w
    on_pub = await entry_of(db_session, "asa-live")
    on_priv = _usage(w.agent, w.p, w.priv, "0.10", external_session_id="asa-live")
    no_issue = _usage(w.agent, w.p, w.pub, "0.10", external_session_id="asa-live")
    no_issue.issue_id = None
    db_session.add_all([on_priv, no_issue])
    await db_session.flush()
    db_session.add_all(
        [
            activity(on_pub, categories={"edit": {"count": 1, "seconds": 10}}, lines_added=1),
            activity(on_priv, thread="p", categories={"edit": {"count": 2, "seconds": 500}}, lines_added=2),
            activity(no_issue, thread="n", categories={"edit": {"count": 3, "seconds": 900}}, lines_added=4),
        ]
    )
    await db_session.commit()
    found = await _svc.activity_for_session(db_session, w.manager, w.p, w.live)
    assert found is not None
    assert found.totals.lines_added == 7
    assert [(p.issue_id, p.totals.lines_added) for p in found.issues] == [(w.priv.id, 2), (w.pub.id, 1), (None, 4)]
    labels = await _svc.issue_labels(db_session, w.manager, {w.pub.id, w.priv.id})
    assert labels[w.pub.id][0] == w.pub.display_key
    # The member may not see the private issue: its label is withheld.
    assert set(await _svc.issue_labels(db_session, w.member, {w.pub.id, w.priv.id})) == {w.pub.id}


async def test_reader_with_own_visibility_sees_none(db_session: AsyncSession, world: TimelineWorld) -> None:
    t, w = world, world.w
    db_session.add(activity(await entry_of(db_session, "asa-live"), lines_added=3))
    await db_session.commit()
    assert await _svc.activity_for_session(db_session, t.dev, w.p, w.live) is None


async def test_rows_of_a_hidden_issue_do_not_count(db_session: AsyncSession, world: TimelineWorld) -> None:
    t, w = world, world.w
    role = Role(
        name="ASA AllUsage",
        permissions=["view_issues", "manage_project", "view_ai_usage"],
        builtin=0,
        issues_visibility="default",
        ai_usage_visibility="all",
    )
    lead = UserFactory.build(login="asa_lead_all", status="active")
    db_session.add_all([role, lead])
    await db_session.flush()
    member = Member(user_id=lead.id, project_id=w.p.id)
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=role.id))
    on_child = _usage(w.agent, w.p, t.child_issue, "0.10", external_session_id="asa-live")
    db_session.add(on_child)
    await db_session.flush()
    db_session.add_all(
        [
            activity(await entry_of(db_session, "asa-live"), lines_added=1),
            activity(on_child, thread="t-child", lines_added=100),
        ]
    )
    await db_session.commit()
    clear_role_cache(db_session)

    manager = await _svc.activity_for_session(db_session, w.manager, w.p, w.live)
    assert manager is not None and manager.totals.lines_added == 101
    assert len(manager.issues) == 2
    found = await _svc.activity_for_session(db_session, lead, w.p, w.live)
    assert found is not None
    assert found.totals.lines_added == 1
    assert [p.issue_id for p in found.issues] == [w.pub.id]
