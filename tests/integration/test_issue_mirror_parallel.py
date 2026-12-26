"""Two deliveries of one forge issue in parallel claim its link once (real transactions, so ``serial``).

The claim is ``INSERT ... ON CONFLICT DO NOTHING RETURNING`` at READ
COMMITTED: the second insert waits on the unique index until the first
commits, then finds the row and inserts nothing. Everything written is
deleted at the end.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.models.issue_mirror import MirroredIssue
from specivo.models.project import Project
from specivo.services.issue_mirror import processing
from specivo.services.issue_mirror import text as mirror_text
from tests.factories.project import ProjectFactory
from tests.fixtures.forge_hooks import REPO, issues_payload, make_integration

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


async def test_two_parallel_claims_make_one_link(db_engine: AsyncEngine) -> None:
    from specivo.hooks.providers import get_provider

    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        project = ProjectFactory.build(key="GHMPA", identifier="ghmpa", name="Parallel mirror")
        setup.add(project)
        await setup.commit()
        integration = await make_integration(setup, project)
    event = get_provider("github").parse_issue(issues_payload())
    assert event is not None
    facts = mirror_text.facts(event, "forge.example.com", REPO)
    try:
        first = AsyncSession(db_engine)
        second = AsyncSession(db_engine)
        async with first, second:
            claimed = await processing._claim(first, integration, event, facts)
            assert claimed is not None
            waiting = asyncio.create_task(processing._claim(second, integration, event, facts))
            await asyncio.sleep(0.3)
            assert not waiting.done(), "the second claim waits for the first transaction"
            await first.commit()
            assert await asyncio.wait_for(waiting, 5) is None
            await second.commit()
        async with AsyncSession(db_engine) as check:
            count = await check.scalar(
                select(func.count()).select_from(MirroredIssue).where(MirroredIssue.project_id == project.id)
            )
            assert count == 1
    finally:
        async with AsyncSession(db_engine) as cleanup:
            await cleanup.execute(delete(Project).where(Project.id == project.id))
            await cleanup.commit()


async def test_two_whole_parallel_runs_make_one_issue(db_engine: AsyncEngine) -> None:
    """Two deliveries of the same forge issue, processed at once by two workers, end as one issue."""
    from specivo.models.issue import Issue
    from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
    from specivo.models.repository import RepositoryDelivery
    from specivo.models.user import User
    from specivo.services import repository_git_membership
    from specivo.services.repository_git_membership import issue_mirror_role
    from specivo.services.repository_hooks import process_delivery
    from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
    from tests.factories.user import UserFactory

    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        status = StatusFactory.build(name="Ghm Parallel New")
        priority = PriorityFactory.build(name="Ghm Parallel Normal", is_default=True)
        actor = UserFactory.build(login="ghm_parallel_admin", email="parallel-admin@example.com", is_admin=True)
        setup.add_all([status, priority, actor])
        await setup.flush()
        tracker = TrackerFactory.build(name="Ghm Parallel Bug", default_status_id=status.id)
        project = ProjectFactory.build(key="GHMPB", identifier="ghmpb", name="Parallel mirror runs")
        setup.add_all([tracker, project])
        await setup.flush()
        integration = await make_integration(
            setup, project, settings={"issue_mirror": {"enabled": True, "tracker_id": tracker.id}}
        )
        role = await issue_mirror_role(setup)
        await repository_git_membership.sync(setup, project.id, role.id if role else None, actor=actor)
        rows = [
            RepositoryDelivery(
                integration_id=integration.id,
                provider="github",
                delivery_id=f"parallel-{n}",
                event="issues",
                status="accepted",
                payload=issues_payload(),
            )
            for n in (1, 2)
        ]
        setup.add_all(rows)
        await setup.commit()
        ids = [row.id for row in rows]
        lookups = (status.id, priority.id, tracker.id, actor.id)

    async def _worker(row_id: int):
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            result = await process_delivery(session, row_id)
            await session.commit()
            return result

    try:
        await asyncio.wait_for(asyncio.gather(*(_worker(row_id) for row_id in ids)), 30)
        async with AsyncSession(db_engine) as check:
            issues = await check.scalar(select(func.count()).select_from(Issue).where(Issue.project_id == project.id))
            links = await check.scalar(
                select(func.count()).select_from(MirroredIssue).where(MirroredIssue.project_id == project.id)
            )
            statuses = (
                await check.execute(select(RepositoryDelivery.status).where(RepositoryDelivery.id.in_(ids)))
            ).scalars()
            assert (issues, links) == (1, 1)
            assert "failed" not in set(statuses)
    finally:
        async with AsyncSession(db_engine) as cleanup:
            await cleanup.execute(delete(Project).where(Project.id == project.id))
            await cleanup.execute(delete(Tracker).where(Tracker.id == lookups[2]))
            await cleanup.execute(delete(IssueStatus).where(IssueStatus.id == lookups[0]))
            await cleanup.execute(delete(IssuePriority).where(IssuePriority.id == lookups[1]))
            await cleanup.execute(delete(User).where(User.id == lookups[3]))
            await cleanup.commit()
