"""Check migration 0229 (external image copies) both ways, inside the test's transaction (rolled back after)."""

from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0229_external_image_copies.py"


def _exists(connection: Connection) -> bool:
    return connection.execute(text("SELECT to_regclass('public.external_image_copies') IS NOT NULL")).scalar_one()


def _exercise(connection: Connection) -> None:
    migration = run_path(str(_MIGRATION))
    assert migration["down_revision"] == "0228"
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        assert not _exists(connection)
        migration["upgrade"]()
    assert _exists(connection)
    connection.execute(
        text("INSERT INTO external_image_copies (key, url) VALUES (:key, 'https://other.example.net/a.png')"),
        {"key": "a" * 64},
    )
    row = connection.execute(text("SELECT status, attempts FROM external_image_copies")).one()
    assert tuple(row) == ("pending", 0)
    with pytest.raises(Exception, match="uq_external_image_copies_key"):
        with connection.begin_nested():
            connection.execute(
                text("INSERT INTO external_image_copies (key, url) VALUES (:key, 'https://other.example.net/b.png')"),
                {"key": "a" * 64},
            )


async def test_external_image_copies_upgrade_and_downgrade(db_session: AsyncSession) -> None:
    connection = await db_session.connection()
    await connection.run_sync(_exercise)
