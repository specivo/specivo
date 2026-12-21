"""An existing embedding pair survives a downgrade and upgrade with a keyword pair present."""

import runpy
from pathlib import Path

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import text

from specivo.models.search import EmbeddingModel
from tests.integration.link_graph_helpers import build_world, issue
from tests.integration.link_suggestion_helpers import _no_queued_tasks

pytestmark = [pytest.mark.integration, pytest.mark.serial, pytest.mark.asyncio(loop_scope="function")]
assert _no_queued_tasks
_MIGRATION = Path(__file__).resolve().parents[2] / "alembic/versions/0175_keyword_link_suggestions.py"


async def test_embedding_rows_survive_keyword_migration(db_session):
    world = await build_world(db_session, "KLM")
    one = await issue(db_session, world, world.home, "First invoice")
    two = await issue(db_session, world, world.home, "Second invoice")
    model = EmbeddingModel(name="klm-mock", model_name="klm-mock", provider="mock", dimensions=32)
    db_session.add(model)
    await db_session.flush()
    migration = runpy.run_path(str(_MIGRATION))
    child = runpy.run_path(str(_MIGRATION.with_name("0176_cross_project_suggestions.py")))

    def migrate(connection, direction):
        with Operations.context(MigrationContext.configure(connection)):
            if direction == "downgrade":
                child["downgrade"]()
            migration[direction]()
            if direction == "upgrade":
                child["upgrade"]()

    connection = await db_session.connection()
    insert = """
        INSERT INTO entity_suggestions (project_id, model_id, source_issue_id, target_issue_id, score, status)
        VALUES (:project, :model, :one, :two, 0.75, 'suggested')
    """
    refs = {"project": world.home.id, "model": model.id, "one": one.id, "two": two.id}
    await connection.run_sync(migrate, "downgrade")
    await db_session.execute(text(insert), refs)
    await connection.run_sync(migrate, "upgrade")
    keyword = (
        insert.replace("project_id, model_id", "project_id, target_project_id, model_id")
        .replace("VALUES (:project,", "VALUES (:project, :project,")
        .replace("score, status", "score, status, method")
        .replace("0.75, 'suggested'", "0.75, 'suggested', 'keyword'")
    )
    await db_session.execute(text(keyword), {**refs, "model": None})
    assert (await db_session.execute(text("SELECT method FROM entity_suggestions ORDER BY id"))).scalars().all() == [
        "embedding",
        "keyword",
    ]
    await connection.run_sync(migrate, "downgrade")
    assert (await db_session.execute(text("SELECT model_id FROM entity_suggestions"))).scalar_one() == model.id
    await connection.run_sync(migrate, "upgrade")
