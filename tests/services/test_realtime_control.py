"""Control messages from the services that end sessions, disable users and change access.

``control.session_revoked`` is sent at once (``publish_now``) by every
revocation; ``control.user_disabled`` and ``control.access_changed`` are
queued and sent after commit, so a rollback sends nothing.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.security import mark_sessions_revoked
from specivo.models.role import Role
from specivo.schemas.project import ProjectUpdate
from specivo.schemas.role import RoleUpdate
from specivo.services.project_service import Principal, ProjectService
from specivo.services.role_service import RoleService
from specivo.services.user_group_service import UserGroupService
from specivo.services.user_service import UserService
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> dict[str, Any]:
    project = ProjectFactory.build(key="RCT", name="Realtime control", identifier="rct", is_public=False)
    user = UserFactory.build(login="rct_user", email="rct_user@example.com")
    admin = AdminUserFactory.build(login="rct_admin", email="rct_admin@example.com")
    role = Role(name="rct-role", permissions=["view_issues"], builtin=0, issues_visibility="default")
    db_session.add_all([project, user, admin, role])
    await db_session.commit()
    return {"project": project, "user": user, "admin": admin, "role": role}


def payloads(recorder, msg_type: str) -> list[dict[str, Any]]:
    return [dict(e.payload) for e in recorder.flush() if e.type == msg_type]


async def test_revoking_sessions_sends_session_revoked_at_once(realtime_recorder):
    first, second = uuid.uuid4(), uuid.uuid4()
    await mark_sessions_revoked([first, second, first])
    assert [(e.type, dict(e.payload)) for e in realtime_recorder.published] == [
        ("control.session_revoked", {"session_id": str(first)}),
        ("control.session_revoked", {"session_id": str(second)}),
    ]


async def test_deactivation_sends_user_disabled_after_commit(db_session: AsyncSession, world, realtime_recorder):
    await UserService().deactivate(db_session, world["user"], reason="admin", actor_id=world["admin"].id)
    assert realtime_recorder.flush() == []
    await db_session.commit()
    assert payloads(realtime_recorder, "control.user_disabled") == [{"user_id": world["user"].id}]


async def test_rolled_back_deactivation_sends_no_user_disabled(db_session: AsyncSession, world, realtime_recorder):
    await UserService().deactivate(db_session, world["user"], reason="admin", actor_id=world["admin"].id)
    await db_session.rollback()
    await db_session.commit()
    assert realtime_recorder.flush() == []


async def test_membership_changes_send_access_changed(db_session: AsyncSession, world, realtime_recorder):
    service, project, user = ProjectService(), world["project"], world["user"]
    principal = Principal.user(user.id)
    expected = {"project_id": project.id, "user_id": user.id}

    await service.add_member(db_session, project, principal, [world["role"].id])
    await db_session.commit()
    assert payloads(realtime_recorder, "control.access_changed") == [expected]

    await service.update_member_roles(db_session, project, principal, [world["role"].id])
    await db_session.commit()
    assert payloads(realtime_recorder, "control.access_changed") == [expected]

    await service.remove_member(db_session, project, principal)
    await db_session.commit()
    assert payloads(realtime_recorder, "control.access_changed") == [expected]


async def test_group_membership_changes_send_access_changed(db_session: AsyncSession, world, realtime_recorder):
    groups = UserGroupService()
    group = await groups.create(db_session, "rct-group")
    await groups.add_user(db_session, group.id, world["user"].id)
    await db_session.commit()
    assert payloads(realtime_recorder, "control.access_changed") == [{"user_id": world["user"].id}]

    await groups.remove_user(db_session, group.id, world["user"].id)
    await db_session.commit()
    assert payloads(realtime_recorder, "control.access_changed") == [{"user_id": world["user"].id}]

    await groups.delete(db_session, group.id)
    await db_session.commit()
    assert payloads(realtime_recorder, "control.access_changed") == [{}]


async def test_project_visibility_change_sends_access_changed(db_session: AsyncSession, world, realtime_recorder):
    service, project = ProjectService(), world["project"]
    await service.update(db_session, project, ProjectUpdate(name="Renamed"))
    await db_session.commit()
    assert payloads(realtime_recorder, "control.access_changed") == []

    await service.update(db_session, project, ProjectUpdate(is_public=True))
    await db_session.commit()
    assert payloads(realtime_recorder, "control.access_changed") == [{"project_id": project.id}]


async def test_role_change_sends_access_changed_for_every_grant(db_session: AsyncSession, world, realtime_recorder):
    role = world["role"]
    await RoleService().update(
        db_session, role.id, RoleUpdate(lock_version=role.lock_version, permissions=["view_issues", "add_issues"])
    )
    await db_session.commit()
    assert payloads(realtime_recorder, "control.access_changed") == [{}]


async def test_cli_promotion_to_admin_sends_access_changed(db_session: AsyncSession, world, realtime_recorder):
    from specivo.cli.admin import _create_admin

    await _create_admin(db_session, world["user"].login, world["user"].email, "unused-password")
    assert world["user"].is_admin is True
    assert payloads(realtime_recorder, "control.access_changed") == [{"user_id": world["user"].id}]


async def test_issue_tracking_toggle_sends_access_changed(db_session: AsyncSession, world, realtime_recorder):
    service, project = ProjectService(), world["project"]
    expected = [{"project_id": project.id}]

    await service.toggle_module(db_session, project, "issue_tracking", False)
    await db_session.commit()
    assert payloads(realtime_recorder, "control.access_changed") == expected

    # Already off: nothing changes, nothing is sent.
    await service.toggle_module(db_session, project, "issue_tracking", False)
    await db_session.commit()
    assert payloads(realtime_recorder, "control.access_changed") == []

    await service.set_modules(db_session, project, {"issue_tracking": True, "wiki": True})
    await db_session.commit()
    assert payloads(realtime_recorder, "control.access_changed") == expected

    # Another module does not change live grants.
    await service.toggle_module(db_session, project, "wiki", False)
    await db_session.commit()
    assert payloads(realtime_recorder, "control.access_changed") == []
