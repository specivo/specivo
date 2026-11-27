"""Two writers on the same groups at once leave one unread row per user and group, and never deadlock.

Needs two real connections, so the rows it builds are committed for real and
deleted at the end (``serial``: nothing else may see them meanwhile).
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.models.notification import Notification
from specivo.models.project import Project
from specivo.models.user import User
from specivo.services.notification_writer import RowSpec, upsert_rows
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service, pytest.mark.serial]


def _rows(users: list[int], project_id: int, issue_id: int) -> list[RowSpec]:
    return [
        RowSpec(
            user_id=uid,
            kind="comment",
            reason="watching",
            project_id=project_id,
            issue_id=issue_id,
            journal_id=None,
            actor_id=None,
            at=utcnow(),
        )
        for uid in users
    ]


async def test_concurrent_writers_merge_into_one_row_without_deadlock(db_engine: AsyncEngine) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        status = StatusFactory.build(name="NWC Open")
        setup.add(status)
        await setup.flush()
        tracker = TrackerFactory.build(name="NWC Task", default_status_id=status.id)
        priority = PriorityFactory.build(name="NWC Normal")
        project = ProjectFactory.build(key="NWC", identifier="nwc")
        users = [UserFactory.build(login=f"nwc_user_{n}", status="active") for n in range(2)]
        setup.add_all([tracker, priority, project, *users])
        await setup.flush()
        issue = IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            author_id=users[0].id,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=priority.id,
        )
        setup.add(issue)
        await setup.commit()
    user_ids = [u.id for u in users]

    try:
        async with AsyncSession(db_engine) as first, AsyncSession(db_engine) as second:
            await upsert_rows(first, _rows(user_ids, project.id, issue.id))
            # The second writer names the users in the other order; the global lock order keeps it waiting, not
            # deadlocked, until the first commits.
            waiting = asyncio.create_task(upsert_rows(second, _rows(user_ids[::-1], project.id, issue.id)))
            await asyncio.sleep(0.3)
            assert not waiting.done()
            await first.commit()
            written = await asyncio.wait_for(waiting, timeout=10)
            await second.commit()
        assert [w.inserted for w in written] == [False, False]

        async with AsyncSession(db_engine) as check:
            rows = (
                await check.execute(
                    select(Notification.user_id, Notification.event_count).where(Notification.issue_id == issue.id)
                )
            ).all()
        assert sorted(map(tuple, rows)) == sorted((uid, 2) for uid in user_ids)
    finally:
        async with AsyncSession(db_engine) as cleanup:
            await cleanup.execute(delete(Notification).where(Notification.issue_id == issue.id))
            await cleanup.execute(delete(Issue).where(Issue.id == issue.id))
            await cleanup.execute(delete(Project).where(Project.id == project.id))
            await cleanup.execute(delete(User).where(User.id.in_(user_ids)))
            await cleanup.execute(delete(Tracker).where(Tracker.id == tracker.id))
            await cleanup.execute(delete(IssuePriority).where(IssuePriority.id == priority.id))
            await cleanup.execute(delete(IssueStatus).where(IssueStatus.id == status.id))
            await cleanup.commit()
