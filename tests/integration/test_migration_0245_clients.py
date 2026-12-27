"""Clients (0245): external participants survive the way up and down, and the permission goes with the tables."""

import json
from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.factories.project import ProjectFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]
_VERSION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0245_clients.py"


def _run(connection: Connection, sql: str, **params: object) -> list[tuple]:
    result = connection.execute(text(sql), params)
    return [tuple(row) for row in result.all()] if result.returns_rows else []


def _exercise(connection: Connection, project_id: int) -> None:
    migration = run_path(str(_VERSION))
    _run(
        connection,
        "INSERT INTO roles (name, permissions, builtin, issues_visibility, position)"
        " VALUES ('Clients 0245', CAST(:p AS jsonb), 0, 'default', 99), ('Other 0245', CAST(:o AS jsonb), 0,"
        " 'default', 100)",
        p=json.dumps(["view_issues", "manage_clients"]),
        o=json.dumps(["view_issues"]),
    )
    people = "SELECT name, organisation FROM external_participants WHERE project_id = :p ORDER BY name"
    roles = "SELECT permissions FROM roles WHERE name LIKE '% 0245' ORDER BY name"
    with Operations.context(MigrationContext.configure(connection)):
        _run(
            connection,
            "INSERT INTO external_participants (project_id, name, organisation, origin)"
            " VALUES (:p, 'Dana Wong', 'Harbour Lines', 'person')",
            p=project_id,
        )
        migration["downgrade"]()
        assert _run(connection, people, p=project_id) == [("Dana Wong", "Harbour Lines")]
        assert _run(connection, roles) == [(["view_issues"],), (["view_issues"],)]
        assert _run(connection, "SELECT to_regclass('clients'), to_regclass('client_projects')") == [(None, None)]
        # A chat keeps its client's id through the way down, so no new client may get that id.
        _run(
            connection,
            "INSERT INTO conv.conversations (project_id, kind, number, lock_version, client_id)"
            " VALUES (:p, 'chat', 1, 1, 9245)",
            p=project_id,
        )
        migration["upgrade"]()
    assert _run(connection, people, p=project_id) == [("Dana Wong", "Harbour Lines")]
    assert _run(connection, "SELECT count(*) FROM clients") == [(0,)]
    ours = "INSERT INTO clients (name, key, lock_version) VALUES ('Harbour Lines', 'harbour', 1) RETURNING id"
    client_id = _run(connection, ours)[0][0]
    assert client_id == 9246
    _run(connection, "INSERT INTO client_projects (client_id, project_id) VALUES (:c, :p)", c=client_id, p=project_id)
    _run(connection, "UPDATE external_participants SET client_id = :c WHERE project_id = :p", c=client_id, p=project_id)
    _run(connection, "DELETE FROM clients WHERE id = :c", c=client_id)
    left = "SELECT name, client_id FROM external_participants WHERE project_id = :p"
    assert _run(connection, left, p=project_id) == [("Dana Wong", None)]
    assert _run(connection, "SELECT count(*) FROM client_projects") == [(0,)]


async def test_people_survive_and_nothing_is_made_from_their_organisation(db_session: AsyncSession) -> None:
    project = ProjectFactory.build(key="CLM", identifier="clm", name="Clients migration")
    db_session.add(project)
    await db_session.flush()
    project_id = project.id
    await db_session.run_sync(lambda session: _exercise(session.connection(), project_id))
