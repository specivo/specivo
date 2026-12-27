"""The replay key of repository integrations (0252): none after the upgrade, and the way down keeps the rest."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession

from tests.factories.project import ProjectFactory
from tests.fixtures.forge_hooks import make_integration

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]
_VERSION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0252_issue_replay_key.py"


def _exercise(connection: Connection, integration_id: int, secret: str) -> None:
    migration = run_path(str(_VERSION))
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        migration["upgrade"]()
    row = connection.execute(
        text("SELECT secret_encrypted, replay_key_encrypted FROM repository_integrations WHERE id = :id"),
        {"id": integration_id},
    ).one()
    assert tuple(row) == (secret, None)


async def test_integrations_keep_their_secret(db_session: AsyncSession) -> None:
    project = ProjectFactory.build(key="RPLAY", identifier="rplay", name="Replay")
    db_session.add(project)
    await db_session.flush()
    integration = await make_integration(db_session, project)
    await db_session.run_sync(
        lambda session: _exercise(session.connection(), integration.id, integration.secret_encrypted)
    )
