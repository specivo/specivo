"""Two deliveries of one forge issue in parallel claim its link once (real transactions, so ``serial``).

The claim is ``INSERT ... ON CONFLICT ... RETURNING`` at READ
COMMITTED: the second insert waits on the unique index until the first
commits, then finds the row and inserts nothing. Everything written is
deleted at the end.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.models.issue_mirror import MirroredIssue
from specivo.models.project import Project
from specivo.models.repository import RepositoryIntegration
from specivo.services.issue_mirror import processing
from specivo.services.issue_mirror import text as mirror_text
from specivo.services.issue_mirror.work import MirrorWork
from tests.factories.project import ProjectFactory
from tests.fixtures.forge_hooks import REPO, comment_payload, issues_payload, make_integration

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
            now = datetime.now(UTC)
            works = [MirrorWork(s, integration, event, "forge.example.com", now) for s in (first, second)]
            claimed = await processing._claim(works[0], facts)
            assert claimed is not None
            waiting = asyncio.create_task(processing._claim(works[1], facts))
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


@asynccontextmanager
async def _mirroring_project(db_engine: AsyncEngine, key: str) -> AsyncIterator[tuple[int, int]]:
    """``(project id, integration id)`` of a committed project that mirrors issues; deleted at the end."""
    from specivo.models.lookups import IssuePriority, IssueStatus, Tracker
    from specivo.models.user import User
    from specivo.services import repository_git_membership
    from specivo.services.repository_git_membership import issue_mirror_role
    from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
    from tests.factories.user import UserFactory

    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        status = StatusFactory.build(name=f"{key} New")
        priority = PriorityFactory.build(name=f"{key} Normal", is_default=True)
        actor = UserFactory.build(login=f"{key.lower()}_admin", email=f"{key.lower()}@example.com", is_admin=True)
        setup.add_all([status, priority, actor])
        await setup.flush()
        tracker = TrackerFactory.build(name=f"{key} Bug", default_status_id=status.id)
        project = ProjectFactory.build(key=key, identifier=key.lower(), name=f"Parallel mirror runs {key}")
        setup.add_all([tracker, project])
        await setup.flush()
        integration = await make_integration(
            setup, project, settings={"issue_mirror": {"enabled": True, "tracker_id": tracker.id}}
        )
        integration.issue_mirror_since = datetime(2026, 12, 1, tzinfo=UTC)
        role = await issue_mirror_role(setup)
        await repository_git_membership.sync(setup, project.id, role.id if role else None, actor=actor)
        await setup.commit()
    try:
        yield project.id, integration.id
    finally:
        async with AsyncSession(db_engine) as cleanup:
            await cleanup.execute(delete(Project).where(Project.id == project.id))
            await cleanup.execute(delete(Tracker).where(Tracker.id == tracker.id))
            await cleanup.execute(delete(IssueStatus).where(IssueStatus.id == status.id))
            await cleanup.execute(delete(IssuePriority).where(IssuePriority.id == priority.id))
            await cleanup.execute(delete(User).where(User.id == actor.id))
            await cleanup.commit()


async def _process_together(db_engine: AsyncEngine, integration_id: int, *payloads: dict[str, Any]) -> set[str]:
    return await _all_together(db_engine, *((integration_id, payload) for payload in payloads))


async def _all_together(db_engine: AsyncEngine, *deliveries: tuple[int, dict[str, Any]]) -> set[str]:
    """Process every delivery (integration, payload) at once, each by a worker of its own; their final states."""
    from specivo.models.repository import RepositoryDelivery
    from specivo.services.repository_hooks import process_delivery

    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        rows = [
            RepositoryDelivery(
                integration_id=integration_id,
                provider="github",
                delivery_id=str(uuid.uuid4()),
                event="issue_comment" if "comment" in payload else "issues",
                status="accepted",
                payload=payload,
            )
            for integration_id, payload in deliveries
        ]
        setup.add_all(rows)
        await setup.commit()
        ids = [row.id for row in rows]

    async def _worker(row_id: int) -> None:
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            await process_delivery(session, row_id)
            await session.commit()

    await asyncio.wait_for(asyncio.gather(*(_worker(row_id) for row_id in ids)), 30)
    async with AsyncSession(db_engine) as check:
        states = await check.scalars(select(RepositoryDelivery.status).where(RepositoryDelivery.id.in_(ids)))
        return set(states)


async def test_two_whole_parallel_runs_make_one_issue(db_engine: AsyncEngine) -> None:
    """Two deliveries of the same forge issue, processed at once by two workers, end as one issue."""
    from specivo.models.issue import Issue

    async with _mirroring_project(db_engine, "GHMPB") as (project_id, integration_id):
        states = await _process_together(db_engine, integration_id, issues_payload(), issues_payload())
        async with AsyncSession(db_engine) as check:
            issues = await check.scalar(select(func.count()).select_from(Issue).where(Issue.project_id == project_id))
            links = await check.scalar(
                select(func.count()).select_from(MirroredIssue).where(MirroredIssue.project_id == project_id)
            )
        assert (issues, links) == (1, 1)
        assert "failed" not in states


async def test_an_edit_next_to_a_transfer_finds_the_moved_link(db_engine: AsyncEngine) -> None:
    """The edit names the old forge id: whether it runs before or after the transfer, its text is there."""
    from specivo.models.issue import Issue

    times = {"created_at": "2026-12-20T10:00:00Z"}
    changes = {
        "new_issue": {"id": 77, "number": 7},
        "new_repository": {"id": 555, "full_name": "example-org/gadgets", "private": False},
    }
    async with _mirroring_project(db_engine, "GHMPC") as (project_id, integration_id):
        opened = issues_payload(updated_at="2026-12-20T10:00:00Z", **times)
        assert await _process_together(db_engine, integration_id, opened) == {"processed"}
        states = await _process_together(
            db_engine,
            integration_id,
            issues_payload(
                action="transferred", title="Edited", changes=changes, updated_at="2026-12-20T10:02:00Z", **times
            ),
            issues_payload(action="edited", title="Edited", updated_at="2026-12-20T10:01:00Z", **times),
        )
        assert states == {"processed"}
        async with AsyncSession(db_engine) as check:
            row = (
                await check.execute(
                    select(Issue.subject, MirroredIssue.external_id, MirroredIssue.link_state)
                    .join(MirroredIssue, MirroredIssue.issue_id == Issue.id)
                    .where(Issue.project_id == project_id)
                )
            ).one()
        assert tuple(row) == ("Edited", "77", "transferred")


async def test_parallel_deliveries_of_one_comment_make_one_comment(db_engine: AsyncEngine) -> None:
    """Twice created, next to an edit: one comment, with the edited text."""
    from specivo.models.issue import Issue
    from specivo.models.journal import Journal

    async with _mirroring_project(db_engine, "GHMPD") as (project_id, integration_id):
        assert await _process_together(db_engine, integration_id, issues_payload()) == {"processed"}
        states = await _process_together(
            db_engine,
            integration_id,
            comment_payload(),
            comment_payload(),
            comment_payload(action="edited", text="Edited", changed_at="2026-12-20T10:05:00Z"),
        )
        assert states == {"processed"}
        async with AsyncSession(db_engine) as check:
            texts = await check.scalars(
                select(Journal.notes)
                .join(Issue, Issue.id == Journal.issue_id)
                .where(Issue.project_id == project_id, Journal.source == "forge")
            )
            (text,) = texts
        assert text.endswith("Edited")


async def test_the_mirrors_issue_lock_lets_a_person_comment(db_engine: AsyncEngine) -> None:
    """A person's comment checks its issue's key while it holds the history lock the mirror takes next."""
    from sqlalchemy import text

    from specivo.models.journal import Journal
    from specivo.services.issue_mirror.work import lock_issue

    async with _mirroring_project(db_engine, "GHMPE") as (project_id, integration_id):
        await _process_together(db_engine, integration_id, issues_payload())
        async with AsyncSession(db_engine) as worker, AsyncSession(db_engine) as person:
            link = (
                await worker.execute(select(MirroredIssue).where(MirroredIssue.project_id == project_id))
            ).scalar_one()
            issue = await lock_issue(worker, link)
            assert issue is not None
            await person.execute(text("SET LOCAL lock_timeout = '2s'"))
            person.add(
                Journal(issue_id=issue.id, project_id=project_id, user_id=issue.author_id, notes="Hello", sequence=99)
            )
            await person.flush()
            await person.rollback()
            await worker.rollback()


async def test_a_deletion_next_to_the_opened_event_ends_in_no_issue_or_a_marked_one(db_engine: AsyncEngine) -> None:
    """Whichever runs first: no unmarked issue, no failed delivery."""
    times = {"created_at": "2026-12-20T10:00:00Z"}
    async with _mirroring_project(db_engine, "GHMPF") as (project_id, integration_id):
        states = await _process_together(
            db_engine,
            integration_id,
            issues_payload(updated_at="2026-12-20T10:00:00Z", **times),
            issues_payload(action="deleted", updated_at="2026-12-20T10:01:00Z", **times),
        )
        assert states <= {"processed", "ignored"}
        async with AsyncSession(db_engine) as check:
            links = await check.scalars(select(MirroredIssue.link_state).where(MirroredIssue.project_id == project_id))
            assert list(links) == ["deleted_on_forge"]


@pytest.mark.parametrize("first", ["opened", "deleted", "together"])
async def test_another_connections_deletion_next_to_the_opened_event_loses(db_engine: AsyncEngine, first: str) -> None:
    """Two connections, one forge id: the one that opened the issue has it, whatever the other says and when."""
    from specivo.models.issue import Issue

    times = {"created_at": "2026-12-20T10:00:00Z"}
    async with _mirroring_project(db_engine, "GHMPG") as (project_id, integration_id):
        async with AsyncSession(db_engine, expire_on_commit=False) as setup:
            project = await setup.get_one(Project, project_id)
            mine = await setup.get_one(RepositoryIntegration, integration_id)
            other = await make_integration(setup, project, repo="example-org/gadgets", settings=mine.settings)
            other.issue_mirror_since = mine.issue_mirror_since
            await setup.commit()
        opened = (integration_id, issues_payload(updated_at="2026-12-20T10:00:00Z", **times))
        deleted = (
            other.id,
            issues_payload(action="deleted", repo="example-org/gadgets", updated_at="2026-12-20T10:01:00Z", **times),
        )
        rounds = {"opened": [[opened], [deleted]], "deleted": [[deleted], [opened]], "together": [[opened, deleted]]}
        for deliveries in rounds[first]:
            assert await _all_together(db_engine, *deliveries) <= {"processed", "ignored"}
        async with AsyncSession(db_engine) as check:
            rows = await check.execute(
                select(MirroredIssue.link_state, MirroredIssue.integration_id)
                .join(Issue, Issue.id == MirroredIssue.issue_id)
                .where(MirroredIssue.project_id == project_id)
            )
            assert [tuple(row) for row in rows] == [("linked", integration_id)]


@pytest.mark.parametrize("left", ["accepted", "processed"])
async def test_a_deletion_waits_for_a_row_a_worker_holds(db_engine: AsyncEngine, left: str) -> None:
    """The worker gives the row back (an hourly limit, say): its text goes. When it is done, it is left alone."""
    from specivo.models.repository import RepositoryDelivery

    times = {"created_at": "2026-12-20T10:00:00Z"}
    async with _mirroring_project(db_engine, "GHMPH") as (_project_id, integration_id):
        async with AsyncSession(db_engine, expire_on_commit=False) as worker:
            held = RepositoryDelivery(
                integration_id=integration_id,
                provider="github",
                delivery_id=str(uuid.uuid4()),
                event="issues",
                status="accepted",
                payload=issues_payload(updated_at="2026-12-20T10:00:00Z", **times),
            )
            worker.add(held)
            await worker.commit()
            await worker.refresh(held, with_for_update=True)
            gone = issues_payload(action="deleted", updated_at="2026-12-20T10:01:00Z", **times)
            deletion = asyncio.create_task(_process_together(db_engine, integration_id, gone))
            await asyncio.sleep(0.5)
            assert not deletion.done(), "the deletion waits for the worker"
            held.status, held.detail = left, "The worker was here."
            await worker.commit()
            assert await asyncio.wait_for(deletion, 10) == {"ignored"}
            await worker.refresh(held)
            if left == "accepted":
                assert (held.status, held.reason, held.payload) == ("ignored", "deleted_first", None)
            else:
                assert (held.status, held.detail) == ("processed", "The worker was here.")
