"""Project key changes make saved wiki links eligible for backfill."""

from unittest.mock import patch

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from specivo.models.entity_link import EntityLink
from specivo.models.project import Project, ProjectKeyRefreshRequest
from specivo.schemas.project import ProjectCreate
from specivo.services.entity_link_key_refresh import (
    KEY_REFRESH_MAX_ATTEMPTS,
    apply_key_refresh_requests,
    claim_key_refresh,
)
from specivo.services.entity_link_service import EntityLinkService
from specivo.services.link_graph_admin_service import run_full_rebuild, unindexed_project_ids
from specivo.services.project_purge import request_purge
from specivo.services.project_service import ProjectService
from tests.integration.link_graph_helpers import build_world, page, rebuild

pytestmark = pytest.mark.integration


def _factory(db_session):
    return async_sessionmaker(bind=db_session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")


async def _requests(db_session) -> int:
    return int(await db_session.scalar(select(func.count()).select_from(ProjectKeyRefreshRequest)) or 0)


@pytest.mark.parametrize("operation", ["create", "rename", "delete"])
async def test_key_change_rebuilds_an_unchanged_source(db_session, operation):
    world = await build_world(db_session, "KIW")
    service = ProjectService()
    target = world.hidden
    written = target.key if operation == "delete" else "KIFRESH"
    source = await page(db_session, world, world.home, "Overview", f"[[ {written.lower()} : Plans|Read plans]]")
    await rebuild(db_session, source)
    assert world.home.id not in await unindexed_project_ids(db_session)
    with patch("specivo.tasks.entity_links.queue_link_graph_backfill.apply_async") as dispatched:
        if operation == "create":
            target = await service.create(
                db_session, ProjectCreate(name="Planning", identifier="ki-planning", key=written, is_public=False)
            )
        elif operation == "rename":
            await service.rename(db_session, target, written, None, world.admin)
        else:
            await request_purge(db_session, target, world.admin, None)
        dispatched.assert_not_called()
        await db_session.commit()
    # The backfill task is queued once the key change commits.
    dispatched.assert_called_once()
    assert await _requests(db_session) == 1
    if operation != "delete":
        # The text scan waits for the backfill task.
        assert world.home.id not in await unindexed_project_ids(db_session)

    assert await apply_key_refresh_requests(db_session) == 1
    assert await _requests(db_session) == 0
    assert world.home.id in await unindexed_project_ids(db_session)
    summary = await run_full_rebuild(_factory(db_session), world.home.id)
    assert summary["status"] == "success"
    assert world.home.id not in await unindexed_project_ids(db_session)
    targets = list(
        await db_session.scalars(
            select(EntityLink.target_project_id).where(EntityLink.source_wiki_page_id == source.id)
        )
    )
    assert targets == ([] if operation == "delete" else [target.id])


async def test_a_rolled_back_key_change_queues_nothing(db_session):
    world = await build_world(db_session, "KIR")
    with patch("specivo.tasks.entity_links.queue_link_graph_backfill.apply_async") as dispatched:
        await ProjectService().rename(db_session, world.hidden, "KIRBACK", None, world.admin)
        await db_session.rollback()
    dispatched.assert_not_called()
    assert await _requests(db_session) == 0


async def test_a_failing_key_refresh_gives_up_after_the_retry_limit(db_session, monkeypatch):
    world = await build_world(db_session, "KIF")
    source = await page(db_session, world, world.home, "Overview", "[[KIFNEW:Plans|Read plans]]")
    await rebuild(db_session, source)
    with patch("specivo.tasks.entity_links.queue_link_graph_backfill.apply_async"):
        await ProjectService().rename(db_session, world.hidden, "KIFNEW", None, world.admin)
        await db_session.commit()
    await apply_key_refresh_requests(db_session)

    original = EntityLinkService.rebuild_source

    async def broken(self, session, source_type, source_id, **kwargs):
        if (source_type, source_id) == ("wiki_page", source.id):
            raise RuntimeError("source cannot be parsed")
        return await original(self, session, source_type, source_id, **kwargs)

    monkeypatch.setattr(EntityLinkService, "rebuild_source", broken)
    for attempt in range(1, KEY_REFRESH_MAX_ATTEMPTS + 1):
        summary = await run_full_rebuild(_factory(db_session), world.home.id)
        assert summary["failed"] == 1
        if attempt < KEY_REFRESH_MAX_ATTEMPTS:
            assert "key_refresh_abandoned_after" not in summary
            assert world.home.id in await unindexed_project_ids(db_session)
    # The last attempt stops the retries and keeps the failure in the summary.
    assert summary["key_refresh_abandoned_after"] == KEY_REFRESH_MAX_ATTEMPTS
    assert world.home.id not in await unindexed_project_ids(db_session)
    state = (
        await db_session.execute(
            select(Project.links_key_refresh_at, Project.links_key_refresh_attempts).where(Project.id == world.home.id)
        )
    ).one()
    assert tuple(state) == (None, 0)


async def test_runs_that_never_finish_use_up_the_attempts_too(db_session):
    world = await build_world(db_session, "KIC")
    with patch("specivo.tasks.entity_links.queue_link_graph_backfill.apply_async"):
        await ProjectService().create(
            db_session, ProjectCreate(name="Crashing", identifier="kic-crash", key="KICNEW", is_public=False)
        )
        await db_session.commit()
    await page(db_session, world, world.home, "Overview", "[[KICNEW:Plans|Read plans]]")
    await apply_key_refresh_requests(db_session)
    assert world.home.id in await unindexed_project_ids(db_session)
    # Each run that took the refresh on and then died (a killed worker) still counts.
    for _ in range(KEY_REFRESH_MAX_ATTEMPTS):
        assert await claim_key_refresh(db_session, world.home.id) is not None
        await db_session.commit()

    summary = await run_full_rebuild(_factory(db_session), world.home.id)
    assert summary["key_refresh_abandoned_after"] == KEY_REFRESH_MAX_ATTEMPTS
    assert world.home.id not in await unindexed_project_ids(db_session)
