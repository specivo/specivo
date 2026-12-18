"""A bulk update refused for one issue leaves nothing of it behind.

IssueService.update applies fields one by one and can refuse late (a version
or category of another project). Without a savepoint the fields it had already
set on the refused issue stayed in the session and were written, without a
journal entry, when the next issue of the batch was flushed.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.project import EnabledModule
from specivo.models.version import Version
from specivo.services.auth_service import _make_access_token
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


async def test_refused_issue_keeps_none_of_the_batch_changes(client: AsyncClient, db_session: AsyncSession) -> None:
    db = db_session
    status = StatusFactory.build(name="BUR New", position=1, category="backlog")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="BUR Task", default_status_id=status.id)
    normal = PriorityFactory.build(name="BUR Normal", position=1, is_default=True)
    high = PriorityFactory.build(name="BUR High", position=2)
    db.add_all([tracker, normal, high])
    await db.flush()
    a = ProjectFactory.build(key="BURA", identifier="bur-a")
    b = ProjectFactory.build(key="BURB", identifier="bur-b")
    db.add_all([a, b])
    await db.flush()
    db.add_all([EnabledModule(project_id=p.id, name="issue_tracking") for p in (a, b)])
    admin = AdminUserFactory.build(login="bur_admin", status="active")
    db.add(admin)
    version = Version(project_id=a.id, name="1.0", status="open")
    db.add(version)
    await db.flush()

    def issue(project, seq: int) -> Issue:
        return IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            sequence_number=seq,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=normal.id,
            author_id=admin.id,
            subject=f"{project.key} issue",
        )

    refused, accepted = issue(b, 1), issue(a, 1)
    db.add_all([refused, accepted])
    await db.commit()

    resp = await client.post(
        "/api/v1/issues/bulk-update/",
        # The refused issue comes first, so the accepted one is flushed after it.
        json={
            "issue_ids": [refused.id, accepted.id],
            "updates": {"priority_id": high.id, "fixed_version_id": version.id},
        },
        headers={"Authorization": f"Bearer {_make_access_token(admin, get_settings())}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [item["id"] for item in body["failed"]] == [refused.id]
    assert body["failed"][0]["key"] == "BURB-1"
    assert [item["id"] for item in body["succeeded"]] == [accepted.id]

    rows = {
        row.id: row
        for row in (
            await db.execute(
                select(Issue).where(Issue.id.in_([refused.id, accepted.id])).execution_options(populate_existing=True)
            )
        ).scalars()
    }
    assert rows[accepted.id].priority_id == high.id
    assert rows[accepted.id].fixed_version_id == version.id
    assert rows[refused.id].priority_id == normal.id
    assert rows[refused.id].fixed_version_id is None
    assert await db.scalar(select(Journal.id).where(Journal.issue_id == refused.id)) is None


async def test_a_concurrent_edit_is_a_conflict_for_that_issue_only(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
) -> None:
    """Another writer bumps one issue's lock_version between the read and the write: that issue is refused."""
    from sqlalchemy import text

    from specivo.services.issue_service import IssueService

    db = db_session
    status = StatusFactory.build(name="BUC New", position=1, category="backlog")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name="BUC Task", default_status_id=status.id)
    normal = PriorityFactory.build(name="BUC Normal", position=1, is_default=True)
    high = PriorityFactory.build(name="BUC High", position=2)
    db.add_all([tracker, normal, high])
    await db.flush()
    project = ProjectFactory.build(key="BUC", identifier="bu-conflict")
    db.add(project)
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    admin = AdminUserFactory.build(login="buc_admin", status="active")
    db.add(admin)
    await db.flush()
    issues = [
        IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            sequence_number=seq,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=normal.id,
            author_id=admin.id,
            subject=f"Conflict check {seq}",
        )
        for seq in (1, 2, 3)
    ]
    db.add_all(issues)
    await db.commit()
    contested = issues[1]

    real_update = IssueService.update

    async def update_after_another_writer(self, session, issue, data, user, *args, **kwargs):
        if issue.id == contested.id:
            # Another writer saved the issue after it was read: its row has a newer lock_version.
            await session.execute(
                text("UPDATE issues SET lock_version = lock_version + 1 WHERE id = :id"), {"id": issue.id}
            )
        return await real_update(self, session, issue, data, user, *args, **kwargs)

    monkeypatch.setattr(IssueService, "update", update_after_another_writer)
    resp = await client.post(
        "/api/v1/issues/bulk-update/",
        json={"issue_ids": [i.id for i in issues], "updates": {"priority_id": high.id}},
        headers={"Authorization": f"Bearer {_make_access_token(admin, get_settings())}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [(item["id"], item["error"]["code"]) for item in body["failed"]] == [(contested.id, "conflict_lock_version")]
    assert sorted(item["id"] for item in body["succeeded"]) == sorted([issues[0].id, issues[2].id])

    priorities = dict(
        (
            await db.execute(
                select(Issue.id, Issue.priority_id)
                .where(Issue.id.in_([i.id for i in issues]))
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    assert priorities == {issues[0].id: high.id, contested.id: normal.id, issues[2].id: high.id}
