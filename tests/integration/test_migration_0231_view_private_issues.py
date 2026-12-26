"""Check migration 0231 (``view_private_issues`` for Manager) both ways, on data, inside the test's transaction."""

import json
from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

_MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0231_view_private_issues.py"
_ROLES = {
    "Manager": ["view_issues", "add_issues"],
    "Mig0231 Full": ["*"],
    "Mig0231 Developer": ["view_issues", "edit_issues"],
    "Mig0231 Holder": ["view_issues", "view_private_issues"],
}


def _permissions(connection: Connection) -> dict[str, list[str]]:
    rows = connection.execute(
        text("SELECT name, permissions FROM roles WHERE name = ANY(:names)"), {"names": list(_ROLES)}
    )
    return {name: list(permissions) for name, permissions in rows}


def _exercise(connection: Connection) -> None:
    migration = run_path(str(_MIGRATION))
    assert migration["down_revision"] == "0230"
    # A Manager whose permissions were ticked one by one (the seeded one has Full access).
    connection.execute(text("DELETE FROM roles WHERE name = 'Manager'"))
    for name, permissions in _ROLES.items():
        connection.execute(
            text(
                "INSERT INTO roles (name, position, assignable, builtin, permissions, issues_visibility, settings) "
                "VALUES (:name, 99, true, 0, CAST(:permissions AS jsonb), 'default', CAST('{}' AS jsonb))"
            ),
            {"name": name, "permissions": json.dumps(permissions)},
        )
    with Operations.context(MigrationContext.configure(connection)):
        migration["downgrade"]()
        down = _permissions(connection)
        assert down["Mig0231 Holder"] == ["view_issues"]
        assert down["Manager"] == ["view_issues", "add_issues"]
        migration["upgrade"]()
        up = _permissions(connection)
        assert up["Manager"] == ["view_issues", "add_issues", "view_private_issues"]
        assert up["Mig0231 Full"] == ["*"]
        assert up["Mig0231 Developer"] == ["view_issues", "edit_issues"]
        assert up["Mig0231 Holder"] == ["view_issues"]
        # Idempotent on a Manager that already holds it.
        migration["upgrade"]()
        assert _permissions(connection)["Manager"] == ["view_issues", "add_issues", "view_private_issues"]
        migration["downgrade"]()
        assert _permissions(connection)["Manager"] == ["view_issues", "add_issues"]


async def test_view_private_issues_upgrade_and_downgrade(db_session: AsyncSession) -> None:
    connection = await db_session.connection()
    await connection.run_sync(_exercise)
