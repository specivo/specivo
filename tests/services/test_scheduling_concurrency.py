"""Two cascades over overlapping chains at once: one applies, the other gets 409 ``plan_changed``, no deadlock.

Needs two real connections, so the rows it builds are committed for real and
deleted at the end (``serial``: nothing else may see them meanwhile).
"""

from __future__ import annotations

import asyncio
from datetime import date

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.models.issue import Issue
from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.models.project import Project
from specivo.models.relation import IssueRelation
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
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


async def test_overlapping_applies_queue_and_the_second_is_refused(db_engine: AsyncEngine) -> None:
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

        # A precedes B precedes C; X precedes B too: the two cascades share B and C.
        a, b, c, x = (
            make(1, dec(1), dec(5)),
            make(2, dec(6), dec(10)),
            make(3, dec(11), dec(12)),
            make(4, dec(1), dec(5)),
        )
        setup.add_all([a, b, c, x])
        await setup.flush()
        setup.add_all(
            [
                IssueRelation(issue_from_id=a.id, issue_to_id=b.id, relation_type="precedes", delay=0),
                IssueRelation(issue_from_id=b.id, issue_to_id=c.id, relation_type="precedes", delay=0),
                IssueRelation(issue_from_id=x.id, issue_to_id=b.id, relation_type="precedes", delay=0),
            ]
        )
        await setup.commit()
    ids = [a.id, b.id, c.id, x.id]

    try:
        async with AsyncSession(db_engine) as first, AsyncSession(db_engine) as second:
            actor_one = await first.get(User, admin.id)
            actor_two = await second.get(User, admin.id)
            assert actor_one is not None and actor_two is not None
            from_a = [Change(a.id, due=dec(8))]
            from_x = [Change(x.id, due=dec(9))]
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

        async with AsyncSession(db_engine) as check:
            rows = (
                await check.execute(select(Issue.id, Issue.start_date, Issue.due_date).where(Issue.id.in_(ids)))
            ).all()
        found = {row[0]: (row[1], row[2]) for row in rows}
        assert found[b.id] == (dec(9), dec(13))
        assert found[c.id] == (dec(14), dec(15))
        assert found[x.id] == (dec(1), dec(5))
    finally:
        async with AsyncSession(db_engine) as cleanup:
            await cleanup.execute(delete(IssueRelation).where(IssueRelation.issue_from_id.in_(ids)))
            await cleanup.execute(delete(Issue).where(Issue.id.in_(ids)))
            await cleanup.execute(delete(SecurityAuditLog).where(SecurityAuditLog.user_id == admin.id))
            await cleanup.execute(delete(Project).where(Project.id == project.id))
            await cleanup.execute(delete(User).where(User.id == admin.id))
            await cleanup.execute(delete(Tracker).where(Tracker.id == tracker.id))
            await cleanup.execute(delete(IssuePriority).where(IssuePriority.id == priority.id))
            await cleanup.execute(delete(IssueStatus).where(IssueStatus.id == status.id))
            await cleanup.commit()
