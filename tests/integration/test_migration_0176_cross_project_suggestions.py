"""Both scope IDs are backfilled and downgrading discards cross-project pairs."""

import runpy
from pathlib import Path

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import text

from tests.integration.link_graph_helpers import build_world, issue
from tests.integration.link_suggestion_helpers import _no_queued_tasks

pytestmark = [pytest.mark.integration, pytest.mark.serial, pytest.mark.asyncio(loop_scope="function")]
assert _no_queued_tasks
_MIGRATION = Path(__file__).resolve().parents[2] / "alembic/versions/0176_cross_project_suggestions.py"


async def test_backfill_and_downgrade(db_session):
    world = await build_world(db_session, "CPM")
    root = await issue(db_session, world, world.home, "Invoice import")
    local = await issue(db_session, world, world.home, "Invoice export")
    remote = await issue(db_session, world, world.hidden, "Invoice export")
    migration = runpy.run_path(str(_MIGRATION))

    def migrate(connection, direction):
        with Operations.context(MigrationContext.configure(connection)):
            migration[direction]()

    connection = await db_session.connection()
    await connection.run_sync(migrate, "downgrade")
    inserts = """
        INSERT INTO entity_suggestions (project_id, method, source_issue_id, target_issue_id, score, status)
        VALUES (:home, 'keyword', :root, :target, 0.75, 'suggested')
    """
    refs = {"home": world.home.id, "root": root.id}
    await db_session.execute(text(inserts), {**refs, "target": local.id})
    await connection.run_sync(migrate, "upgrade")
    stored = text("SELECT project_id, target_project_id FROM entity_suggestions ORDER BY id")
    assert (await db_session.execute(stored)).all() == [(world.home.id, world.home.id)]
    cross_insert = inserts.replace("project_id, method", "project_id, target_project_id, method").replace(
        "VALUES (:home,", "VALUES (:home, :peer,"
    )
    await db_session.execute(text(cross_insert), {**refs, "target": remote.id, "peer": world.hidden.id})
    assert (await db_session.execute(stored)).all() == [
        (world.home.id, world.home.id),
        (world.home.id, world.hidden.id),
    ]
    await connection.run_sync(migrate, "downgrade")
    assert (await db_session.execute(text("SELECT target_issue_id FROM entity_suggestions"))).scalar_one() == local.id
    await connection.run_sync(migrate, "upgrade")
