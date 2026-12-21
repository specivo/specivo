"""Project key changes make saved wiki links eligible for backfill."""

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from specivo.models.entity_link import EntityLink
from specivo.schemas.project import ProjectCreate
from specivo.services.link_graph_admin_service import run_full_rebuild, unindexed_project_ids
from specivo.services.project_service import ProjectService
from tests.integration.link_graph_helpers import build_world, page, rebuild

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("operation", ["create", "rename", "delete"])
async def test_key_change_rebuilds_an_unchanged_source(db_session, operation):
    world = await build_world(db_session, "KIW")
    service = ProjectService()
    target = world.hidden
    written = target.key if operation == "delete" else "KIFRESH"
    source = await page(db_session, world, world.home, "Overview", f"[[ {written.lower()} : Plans|Read plans]]")
    await rebuild(db_session, source)
    assert world.home.id not in await unindexed_project_ids(db_session)
    if operation == "create":
        target = await service.create(
            db_session, ProjectCreate(name="Planning", identifier="ki-planning", key=written, is_public=False)
        )
    elif operation == "rename":
        await service.rename(db_session, target, written, None, world.admin)
    else:
        await service.delete(db_session, target)
    await db_session.commit()

    assert world.home.id in await unindexed_project_ids(db_session)
    factory = async_sessionmaker(bind=db_session.bind, expire_on_commit=False, join_transaction_mode="create_savepoint")
    summary = await run_full_rebuild(factory, world.home.id)
    assert summary["status"] == "success"
    assert world.home.id not in await unindexed_project_ids(db_session)
    targets = list(
        await db_session.scalars(
            select(EntityLink.target_project_id).where(EntityLink.source_wiki_page_id == source.id)
        )
    )
    assert targets == ([] if operation == "delete" else [target.id])
