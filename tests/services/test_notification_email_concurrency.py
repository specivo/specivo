"""Two e-mail runs at once (the sweeper and the immediate task, or two sweepers) never mail a row twice.

Needs two real connections, so the rows it builds are committed for real and
deleted at the end (``serial``: nothing else may see them meanwhile).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
from specivo.models.member import Member, MemberRole
from specivo.models.notification import Notification
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.notification_email import claim_due, deliver_due
from specivo.services.notification_email import send as send_mails
from specivo.services.notification_writer import RowSpec, upsert_rows
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service, pytest.mark.serial]

SEND = "specivo.tasks.notifications.send_notification_email.delay"


async def test_two_runs_at_once_mail_each_row_once(db_engine: AsyncEngine) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        status = StatusFactory.build(name="NEC Open")
        setup.add(status)
        await setup.flush()
        tracker = TrackerFactory.build(name="NEC Task", default_status_id=status.id)
        priority = PriorityFactory.build(name="NEC Normal")
        project = ProjectFactory.build(key="NEC", identifier="nec", is_public=False)
        role = Role(name="NEC Reader", permissions=["view_issues"], builtin=0, issues_visibility="all")
        users = [
            UserFactory.build(login=f"nec_user_{n}", status="active", email=f"nec_user_{n}@example.com")
            for n in range(3)
        ]
        setup.add_all([tracker, priority, project, role, *users])
        await setup.flush()
        members = [Member(project_id=project.id, user_id=u.id) for u in users]
        setup.add_all(members)
        await setup.flush()
        setup.add_all([MemberRole(member_id=m.id, role_id=role.id) for m in members])
        issue = IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            author_id=users[0].id,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=priority.id,
        )
        setup.add(issue)
        await setup.flush()
        now = utcnow()
        await upsert_rows(
            setup,
            [
                RowSpec(
                    user_id=u.id,
                    kind="comment",
                    reason="watching",
                    project_id=project.id,
                    issue_id=issue.id,
                    journal_id=None,
                    actor_id=users[0].id,
                    at=now,
                    email_due_at=now,
                )
                for u in users[1:]
            ],
        )
        await setup.commit()
    user_ids = [u.id for u in users]
    member_ids = [m.id for m in members]

    try:
        with patch(SEND) as send:
            async with AsyncSession(db_engine) as first, AsyncSession(db_engine) as second:
                # The first run holds the rows until it commits; the second skips them instead of waiting.
                taken = await claim_due(first, now=utcnow())
                skipped = await deliver_due(second, now=utcnow())
                await first.commit()
                sent, unsent = send_mails(taken.outgoing)
                # After the first commit nothing is due any more.
                again = await deliver_due(second, now=utcnow())
        assert (taken.selected, len(taken.outgoing), sent, unsent) == (2, 2, 2, [])
        assert (skipped.selected, skipped.sent) == (0, 0)
        assert (again.selected, again.sent) == (0, 0)
        assert sorted(c.args[0] for c in send.call_args_list) == sorted(u.email for u in users[1:])

        async with AsyncSession(db_engine) as check:
            rows = (
                await check.execute(
                    select(Notification.email_due_at, Notification.emailed_event_count).where(
                        Notification.issue_id == issue.id
                    )
                )
            ).all()
        assert sorted(map(tuple, rows)) == [(None, 1), (None, 1)]
    finally:
        async with AsyncSession(db_engine) as cleanup:
            await cleanup.execute(delete(Notification).where(Notification.issue_id == issue.id))
            await cleanup.execute(delete(Issue).where(Issue.id == issue.id))
            await cleanup.execute(delete(MemberRole).where(MemberRole.member_id.in_(member_ids)))
            await cleanup.execute(delete(Member).where(Member.id.in_(member_ids)))
            await cleanup.execute(delete(Project).where(Project.id == project.id))
            await cleanup.execute(delete(Role).where(Role.id == role.id))
            await cleanup.execute(delete(User).where(User.id.in_(user_ids)))
            await cleanup.execute(delete(Tracker).where(Tracker.id == tracker.id))
            await cleanup.execute(delete(IssuePriority).where(IssuePriority.id == priority.id))
            await cleanup.execute(delete(IssueStatus).where(IssueStatus.id == status.id))
            await cleanup.commit()
