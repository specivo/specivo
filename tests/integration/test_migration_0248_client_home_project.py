"""The home project of clients (0248): existing clients get one of their projects, and the way down keeps them."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.factories.project import ProjectFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]
_VERSION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0248_client_home_project.py"
_HOMES = "SELECT name, home_project_id FROM clients WHERE key LIKE 'm0248-%' ORDER BY name"


def _exercise(connection: Connection, first: int, second: int) -> None:
    migration = run_path(str(_VERSION))
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        for name, projects in (("Both", [second, first]), ("None", []), ("One", [second])):
            made = connection.execute(
                text("INSERT INTO clients (name, key, lock_version) VALUES (:n, :k, 1) RETURNING id"),
                {"n": name, "k": f"m0248-{name.lower()}"},
            ).scalar_one()
            for project_id in projects:
                connection.execute(
                    text("INSERT INTO client_projects (client_id, project_id) VALUES (:c, :p)"),
                    {"c": made, "p": project_id},
                )
        migration["upgrade"]()
    homes = [tuple(row) for row in connection.execute(text(_HOMES))]
    assert homes == [("Both", first), ("None", None), ("One", second)]
    connection.execute(text("DELETE FROM projects WHERE id = :p"), {"p": second})
    assert [row[1] for row in connection.execute(text(_HOMES))] == [first, None, None]


async def test_existing_clients_get_a_home(db_session: AsyncSession) -> None:
    projects = [ProjectFactory.build(key=f"HOM{n}", identifier=f"hom{n}", name=f"Home {n}") for n in range(2)]
    db_session.add_all(projects)
    await db_session.flush()
    ids = sorted(project.id for project in projects)
    await db_session.run_sync(lambda session: _exercise(session.connection(), *ids))
