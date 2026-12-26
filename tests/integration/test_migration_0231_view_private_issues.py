"""Check migration 0231 (``view_private_issues`` for Manager) both ways, on data, inside the test's transaction."""

import json
import logging
from functools import partial
from pathlib import Path
from runpy import run_path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member
from specivo.models.user_group import UserGroup, UserGroupMember
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory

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


def _insert_roles(connection: Connection, member_id: int) -> None:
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
    # The Full access role, held by a service account through a group.
    connection.execute(
        text("INSERT INTO member_roles (member_id, role_id) SELECT :mid, id FROM roles WHERE name = 'Mig0231 Full'"),
        {"mid": member_id},
    )


def _exercise(connection: Connection, member_id: int) -> None:
    migration = run_path(str(_MIGRATION))
    assert migration["down_revision"] == "0230"
    _insert_roles(connection, member_id)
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


async def test_view_private_issues_upgrade_and_downgrade(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    project = ProjectFactory.build(key="MIGVPI", identifier="migvpi")
    account = ServiceAccountFactory.build(login="mig0231_agent", status="active")
    group = UserGroup(name="Mig0231 agents")
    db_session.add_all([project, account, group])
    await db_session.flush()
    db_session.add(UserGroupMember(group_id=group.id, user_id=account.id))
    member = Member(project_id=project.id, group_id=group.id)
    db_session.add(member)
    await db_session.flush()

    connection = await db_session.connection()
    with caplog.at_level(logging.WARNING, logger="alembic.runtime.migration"):
        await connection.run_sync(partial(_exercise, member_id=member.id))
    assert "Mig0231 Full" in caplog.text
    assert "mig0231_agent" in caplog.text
    assert "'Manager'" not in caplog.text
