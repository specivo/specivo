"""Cascades and relation changes over the same issues at once: they queue in id order, never deadlock.

Two cascades over overlapping chains: one applies, the other gets 409
``plan_changed``. A relation delete and an apply over its issues: whichever
locks first runs, the other waits and then sees its result.

Needs two real connections, so the rows it builds are committed for real and
deleted at the end (``serial``: nothing else may see them meanwhile).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import date

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.models.project import Project
from specivo.models.relation import IssueRelation
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.relation_service import RelationService
from specivo.services.scheduling_planner import Change, Mode
from specivo.services.scheduling_service import PlanChangedError, SchedulingService
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service, pytest.mark.serial]

_scheduling = SchedulingService()


def dec(day: int) -> date:
    return date(2026, 12, day)


@dataclass
class Rows:
    admin_id: int
    a: Issue
    b: Issue
    c: Issue
    x: Issue
    a_to_b: int


@pytest.fixture
async def rows(db_engine: AsyncEngine) -> AsyncIterator[Rows]:
    """A precedes B precedes C; X precedes B too. Committed for real, deleted afterwards."""
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        status = StatusFactory.build(name="SCC Open")
        setup.add(status)
        await setup.flush()
        tracker = TrackerFactory.build(name="SCC Task", default_status_id=status.id)
        priority = PriorityFactory.build(name="SCC Normal")
        project = ProjectFactory.build(key="SCC", identifier="scc")
        admin = AdminUserFactory.build(login="scc_admin", status="active")
        setup.add_all([tracker, priority, project, admin])
        await setup.flush()

        def make(seq: int, start: date, due: date) -> Issue:
            return IssueFactory.build(
                project_id=project.id,
                project_key=project.key,
                sequence_number=seq,
                author_id=admin.id,
                tracker_id=tracker.id,
                status_id=status.id,
                priority_id=priority.id,
                start_date=start,
                due_date=due,
            )

        a, b, c, x = (
            make(1, dec(1), dec(5)),
            make(2, dec(6), dec(10)),
            make(3, dec(11), dec(12)),
            make(4, dec(1), dec(5)),
        )
        setup.add_all([a, b, c, x])
        await setup.flush()
        a_to_b = IssueRelation(issue_from_id=a.id, issue_to_id=b.id, relation_type="precedes", delay=0)
        setup.add_all(
            [
                a_to_b,
                IssueRelation(issue_from_id=b.id, issue_to_id=c.id, relation_type="precedes", delay=0),
                IssueRelation(issue_from_id=x.id, issue_to_id=b.id, relation_type="precedes", delay=0),
            ]
        )
        await setup.commit()
    ids = [a.id, b.id, c.id, x.id]
    try:
        yield Rows(admin.id, a, b, c, x, a_to_b.id)
    finally:
        async with AsyncSession(db_engine) as cleanup:
            journals = select(Journal.id).where(Journal.issue_id.in_(ids))
            await cleanup.execute(delete(JournalDetail).where(JournalDetail.journal_id.in_(journals)))
            await cleanup.execute(delete(Journal).where(Journal.issue_id.in_(ids)))
            await cleanup.execute(delete(IssueRelation).where(IssueRelation.issue_from_id.in_(ids)))
            await cleanup.execute(delete(Issue).where(Issue.id.in_(ids)))
            await cleanup.execute(delete(SecurityAuditLog).where(SecurityAuditLog.user_id == admin.id))
            await cleanup.execute(delete(Project).where(Project.id == project.id))
            await cleanup.execute(delete(User).where(User.id == admin.id))
            await cleanup.execute(delete(Tracker).where(Tracker.id == tracker.id))
            await cleanup.execute(delete(IssuePriority).where(IssuePriority.id == priority.id))
            await cleanup.execute(delete(IssueStatus).where(IssueStatus.id == status.id))
            await cleanup.commit()


async def stored(db_engine: AsyncEngine, rows: Rows) -> dict[int, tuple[date | None, date | None]]:
    ids = [rows.a.id, rows.b.id, rows.c.id, rows.x.id]
    async with AsyncSession(db_engine) as check:
        found = (await check.execute(select(Issue.id, Issue.start_date, Issue.due_date).where(Issue.id.in_(ids)))).all()
    return {row[0]: (row[1], row[2]) for row in found}


async def test_overlapping_applies_queue_and_the_second_is_refused(db_engine: AsyncEngine, rows: Rows) -> None:
    async with AsyncSession(db_engine) as first, AsyncSession(db_engine) as second:
        actor_one = await first.get(User, rows.admin_id)
        actor_two = await second.get(User, rows.admin_id)
        assert actor_one is not None and actor_two is not None
        from_a = [Change(rows.a.id, due=dec(8))]
        from_x = [Change(rows.x.id, due=dec(9))]
        plan_a = await _scheduling.plan(first, actor_one, from_a)
        plan_x = await _scheduling.plan(second, actor_two, from_x)

        await _scheduling.apply(first, actor_one, from_a, Mode.PUSH, plan_a.plan_token)
        # The second locks the same rows in the same id order: it waits instead of deadlocking.
        waiting = asyncio.create_task(_scheduling.apply(second, actor_two, from_x, Mode.PUSH, plan_x.plan_token))
        await asyncio.sleep(0.3)
        assert not waiting.done()
        await first.commit()
        with pytest.raises(PlanChangedError):
            await asyncio.wait_for(waiting, timeout=10)
        await second.rollback()

    found = await stored(db_engine, rows)
    assert found[rows.b.id] == (dec(9), dec(13))
    assert found[rows.c.id] == (dec(14), dec(15))
    assert found[rows.x.id] == (dec(1), dec(5))


async def test_a_relation_delete_waits_for_an_apply_over_its_issues(db_engine: AsyncEngine, rows: Rows) -> None:
    async with AsyncSession(db_engine) as first, AsyncSession(db_engine) as second:
        actor_one = await first.get(User, rows.admin_id)
        actor_two = await second.get(User, rows.admin_id)
        assert actor_one is not None and actor_two is not None
        from_a = [Change(rows.a.id, due=dec(8))]
        plan_a = await _scheduling.plan(first, actor_one, from_a)
        await _scheduling.apply(first, actor_one, from_a, Mode.PUSH, plan_a.plan_token)
        removing = asyncio.create_task(RelationService().delete(second, rows.a_to_b, actor_two))
        await asyncio.sleep(0.3)
        assert not removing.done()
        await first.commit()
        await asyncio.wait_for(removing, timeout=10)
        await second.commit()

    found = await stored(db_engine, rows)
    assert found[rows.b.id] == (dec(9), dec(13))  # planned over the relation, before it went
    async with AsyncSession(db_engine) as check:
        assert await check.get(IssueRelation, rows.a_to_b) is None


async def test_an_apply_waits_for_a_relation_delete_and_then_is_plan_changed(
    db_engine: AsyncEngine, rows: Rows
) -> None:
    async with AsyncSession(db_engine) as first, AsyncSession(db_engine) as second:
        actor_one = await first.get(User, rows.admin_id)
        actor_two = await second.get(User, rows.admin_id)
        assert actor_one is not None and actor_two is not None
        from_a = [Change(rows.a.id, due=dec(8))]
        plan_a = await _scheduling.plan(second, actor_two, from_a)
        await RelationService().delete(first, rows.a_to_b, actor_one)
        waiting = asyncio.create_task(_scheduling.apply(second, actor_two, from_a, Mode.PUSH, plan_a.plan_token))
        await asyncio.sleep(0.3)
        assert not waiting.done()
        await first.commit()
        with pytest.raises(PlanChangedError):
            await asyncio.wait_for(waiting, timeout=10)
        await second.rollback()

    found = await stored(db_engine, rows)
    assert found[rows.b.id] == (dec(6), dec(10))  # nothing was planned over the old graph
