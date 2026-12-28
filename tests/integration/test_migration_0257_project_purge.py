"""Upgrade and downgrade project purge state with existing projects."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.testing.factories.project import ProjectFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]
_VERSION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0257_project_purge.py"
_COLUMNS = {"deleting_at", "purge_progress", "purge_attempted_at", "purge_attempts", "purge_last_error"}


def _exercise(connection: Connection, project_id: int) -> None:
    migration = run_path(str(_VERSION))
    project = {"id": project_id}
    name_query = text("SELECT name FROM projects WHERE id = :id")
    name = connection.scalar(name_query, project)
    with Operations.context(MigrationContext.configure(connection)):
        with pytest.raises(DBAPIError, match="Finish pending project purges"), connection.begin_nested():
            connection.execute(text("UPDATE projects SET deleting_at = now() WHERE id = :id"), project)
            migration["downgrade"]()

        migration["downgrade"]()
        assert _COLUMNS.isdisjoint(column["name"] for column in inspect(connection).get_columns("projects"))
        assert connection.scalar(name_query, project) == name

        migration["upgrade"]()
        assert _COLUMNS <= {column["name"] for column in inspect(connection).get_columns("projects")}
        assert connection.scalar(name_query, project) == name
        assert connection.execute(
            text("SELECT deleting_at, purge_attempts, purge_progress FROM projects WHERE id = :id"), project
        ).one() == (None, 0, None)


async def test_migration_preserves_a_live_project_and_refuses_to_reveal_pending_ones(db_session: AsyncSession) -> None:
    project = ProjectFactory.build()
    db_session.add(project)
    await db_session.flush()
    await db_session.run_sync(lambda session: _exercise(session.connection(), project.id))
