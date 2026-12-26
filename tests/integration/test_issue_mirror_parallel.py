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
