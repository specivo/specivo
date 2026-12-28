"""Integration tests for Projects API.

Tests cover:
- Project CRUD (create, read, update, delete)
- Child project creation (ltree path)
- Pagination list
- Member add / remove / list
- Module toggle
- Permission enforcement (non-member cannot edit private project)
- Unique constraint violations (409)
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.role import Role
from specivo.models.user import User
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.user import AdminUserFactory, UserFactory

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_role(db_session: AsyncSession, name: str = "Manager") -> Role:
    result = await db_session.execute(select(Role).where(Role.name == name))
    existing = result.scalar_one_or_none()
    if existing:
        return existing
    role = Role(
        name=name,
        permissions=["*"],
        builtin=0,
        assignable=True,
    )
    db_session.add(role)
    await db_session.commit()
    await db_session.refresh(role)
    return role


async def _make_user(db_session: AsyncSession, **kwargs) -> User:
    user = UserFactory.build(**kwargs)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def _make_admin(db_session: AsyncSession, **kwargs) -> User:
    user = AdminUserFactory.build(**kwargs)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def _login(client: AsyncClient, login: str, password: str = "testpassword") -> str:
    resp = await client.post("/api/v1/auth/login/", json={"login": login, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def admin_token(db_session: AsyncSession, client: AsyncClient) -> str:
    user = await _make_admin(db_session, login="admin_proj_test", status="active")
    return await _login(client, user.login)


@pytest_asyncio.fixture
async def user_token(db_session: AsyncSession, client: AsyncClient) -> str:
    user = await _make_user(db_session, login="regular_proj_user", status="active")
    return await _login(client, user.login)


@pytest_asyncio.fixture
async def regular_user(db_session: AsyncSession) -> User:
    return await _make_user(db_session, login="regular_user_b", status="active")


# ---------------------------------------------------------------------------
# Tests: Project CRUD
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_project(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
) -> None:
    resp = await client.post(
        "/api/v1/projects/",
        json={
            "name": "Specivo Tracker",
            "identifier": "specivo-tracker",
            "key": "SPV",
            "description": "Main project",
            "is_public": True,
        },
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["key"] == "SPV"
    assert data["identifier"] == "specivo-tracker"
    assert data["name"] == "Specivo Tracker"
    assert data["path"] == "specivo_tracker"
    assert data["parent_id"] is None
    assert data["parent_key"] is None
    assert data["status"] == 1


@pytest.mark.asyncio
async def test_create_child_project(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
) -> None:
    # Create parent
    await client.post(
        "/api/v1/projects/",
        json={"name": "Parent", "identifier": "parent-proj", "key": "PAR", "is_public": True},
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    # Create child
    resp = await client.post(
        "/api/v1/projects/",
        json={
            "name": "Child Project",
            "identifier": "child-proj",
            "key": "CHD",
            "parent_key": "PAR",
            "is_public": True,
        },
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["key"] == "CHD"
    assert data["parent_key"] == "PAR"
    assert data["path"] == "parent_proj.child_proj"


@pytest.mark.asyncio
async def test_get_project(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
) -> None:
    await client.post(
        "/api/v1/projects/",
        json={"name": "Get Test", "identifier": "get-test", "key": "GET"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    resp = await client.get(
        "/api/v1/projects/GET/",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["key"] == "GET"


@pytest.mark.asyncio
async def test_get_project_not_found(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
) -> None:
    resp = await client.get(
        "/api/v1/projects/NOTEXIST/",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_update_project(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
) -> None:
    await client.post(
        "/api/v1/projects/",
        json={"name": "Update Me", "identifier": "update-me", "key": "UPD"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    resp = await client.patch(
        "/api/v1/projects/UPD/",
        json={"name": "Updated Name", "status": 5},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["name"] == "Updated Name"
    assert data["status"] == 5


@pytest.mark.asyncio
async def test_delete_project(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
) -> None:
    await client.post(
        "/api/v1/projects/",
        json={"name": "Delete Me", "identifier": "delete-me", "key": "DEL"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    resp = await client.delete(
        "/api/v1/projects/DEL/",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 204

    get_resp = await client.get(
        "/api/v1/projects/DEL/",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert get_resp.status_code == 404


@pytest.mark.asyncio
async def test_project_manager_cannot_delete_the_project(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
) -> None:
    """Deleting is irreversible, so even a Manager with every project permission is refused."""
    from specivo.models.member import Member, MemberRole
    from specivo.models.project import Project

    await client.post(
        "/api/v1/projects/",
        json={"name": "Managed", "identifier": "managed", "key": "MGD"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    project = (await db_session.execute(select(Project).where(Project.key == "MGD"))).scalar_one()
    manager = await _make_user(db_session, login="mgd_manager", status="active")
    member = Member(user_id=manager.id, project_id=project.id)
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=(await _make_role(db_session)).id))
    await db_session.commit()
    token = await _login(client, manager.login)

    resp = await client.delete("/api/v1/projects/MGD/", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 403
    resp = await client.get("/api/v1/projects/MGD/", headers={"Authorization": f"Bearer {admin_token}"})
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_project_with_subprojects_is_not_deleted(
    client: AsyncClient,
    admin_token: str,
) -> None:
    auth = {"Authorization": f"Bearer {admin_token}"}
    await client.post(
        "/api/v1/projects/", json={"name": "Parent", "identifier": "parent-p", "key": "PAR"}, headers=auth
    )
    resp = await client.post(
        "/api/v1/projects/",
        json={"name": "Child", "identifier": "child-p", "key": "CHI", "parent_key": "PAR"},
        headers=auth,
    )
    assert resp.status_code == 201, resp.text

    resp = await client.delete("/api/v1/projects/PAR/", headers=auth)
    assert resp.status_code == 409, resp.text
    assert "subprojects" in resp.text
    assert (await client.get("/api/v1/projects/PAR/", headers=auth)).status_code == 200
    assert (await client.get("/api/v1/projects/CHI/", headers=auth)).status_code == 200


@pytest.mark.asyncio
async def test_project_deletion_is_audited(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
) -> None:
    from specivo.models.security_audit import SecurityAuditLog

    auth = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.post(
        "/api/v1/projects/", json={"name": "Audited", "identifier": "audited", "key": "AUD"}, headers=auth
    )
    project_id = resp.json()["id"]
    assert (await client.delete("/api/v1/projects/AUD/", headers=auth)).status_code == 204

    rows = (
        (
            await db_session.execute(
                only_own_audit_rows(select(SecurityAuditLog)).where(
                    SecurityAuditLog.event_type == "project_delete_started"
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].project_id == project_id
    assert rows[0].details["project_key"] == "AUD"
    assert rows[0].details["name"] == "Audited"


@pytest.mark.asyncio
async def test_list_projects(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
) -> None:
    for i in range(3):
        await client.post(
            "/api/v1/projects/",
            json={
                "name": f"List Project {i}",
                "identifier": f"list-project-{i}",
                "key": f"LP{i}",
            },
            headers={"Authorization": f"Bearer {admin_token}"},
        )

    resp = await client.get(
        "/api/v1/projects/",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "items" in data
    assert data["total_count"] >= 3


# ---------------------------------------------------------------------------
# Tests: Unique constraint → 409
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_duplicate_key_returns_409(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
) -> None:
    await client.post(
        "/api/v1/projects/",
        json={"name": "Dup Key", "identifier": "dup-key-1", "key": "DUP"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    resp = await client.post(
        "/api/v1/projects/",
        json={"name": "Dup Key 2", "identifier": "dup-key-2", "key": "DUP"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 409, resp.text


@pytest.mark.asyncio
async def test_duplicate_identifier_returns_409(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
) -> None:
    await client.post(
        "/api/v1/projects/",
        json={"name": "Dup ID", "identifier": "dup-identifier", "key": "DI1"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    resp = await client.post(
        "/api/v1/projects/",
        json={"name": "Dup ID 2", "identifier": "dup-identifier", "key": "DI2"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 409, resp.text


# ---------------------------------------------------------------------------
# Tests: Members
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_add_member(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
    regular_user: User,
) -> None:
    role = await _make_role(db_session, "Developer")

    await client.post(
        "/api/v1/projects/",
        json={"name": "Member Test", "identifier": "member-test", "key": "MBT"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    resp = await client.post(
        "/api/v1/projects/MBT/members/",
        json={"user_id": regular_user.id, "role_ids": [role.id]},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["user_id"] == regular_user.id
    assert "Developer" in data["roles"]


@pytest.mark.asyncio
async def test_list_members(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
    regular_user: User,
) -> None:
    role = await _make_role(db_session, "Viewer")

    await client.post(
        "/api/v1/projects/",
        json={"name": "List Members", "identifier": "list-members", "key": "LMB"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    await client.post(
        "/api/v1/projects/LMB/members/",
        json={"user_id": regular_user.id, "role_ids": [role.id]},
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    resp = await client.get(
        "/api/v1/projects/LMB/members/",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200, resp.text
    members = resp.json()
    user_ids = [m["user_id"] for m in members]
    assert regular_user.id in user_ids


@pytest.mark.asyncio
async def test_remove_member(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
    regular_user: User,
) -> None:
    role = await _make_role(db_session, "Contributor")

    await client.post(
        "/api/v1/projects/",
        json={"name": "Remove Member", "identifier": "remove-member", "key": "RMB"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    await client.post(
        "/api/v1/projects/RMB/members/",
        json={"user_id": regular_user.id, "role_ids": [role.id]},
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    resp = await client.delete(
        f"/api/v1/projects/RMB/members/user/{regular_user.id}/",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 204

    list_resp = await client.get(
        "/api/v1/projects/RMB/members/",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    user_ids = [m["user_id"] for m in list_resp.json()]
    assert regular_user.id not in user_ids


@pytest.mark.asyncio
async def test_update_member_roles(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
    regular_user: User,
) -> None:
    """PATCH replaces a member's roles and response exposes role_ids."""
    dev_role = await _make_role(db_session, "UpdDev")
    mgr_role = await _make_role(db_session, "UpdMgr")

    await client.post(
        "/api/v1/projects/",
        json={"name": "Update Roles", "identifier": "update-roles", "key": "UPR"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    await client.post(
        "/api/v1/projects/UPR/members/",
        json={"user_id": regular_user.id, "role_ids": [dev_role.id]},
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    resp = await client.patch(
        f"/api/v1/projects/UPR/members/user/{regular_user.id}/",
        json={"role_ids": [mgr_role.id]},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["user_id"] == regular_user.id
    assert data["roles"] == ["UpdMgr"]
    assert data["role_ids"] == [mgr_role.id]

    # list_members also exposes role_ids
    list_resp = await client.get(
        "/api/v1/projects/UPR/members/",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert list_resp.status_code == 200
    member_row = next(m for m in list_resp.json() if m["user_id"] == regular_user.id)
    assert member_row["role_ids"] == [mgr_role.id]


@pytest.mark.asyncio
async def test_update_member_roles_empty_rejected(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
    regular_user: User,
) -> None:
    """PATCH with empty role_ids is rejected by schema validation."""
    role = await _make_role(db_session, "UpdEmpty")

    await client.post(
        "/api/v1/projects/",
        json={"name": "Update Empty", "identifier": "update-empty", "key": "UPE"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    await client.post(
        "/api/v1/projects/UPE/members/",
        json={"user_id": regular_user.id, "role_ids": [role.id]},
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    resp = await client.patch(
        f"/api/v1/projects/UPE/members/user/{regular_user.id}/",
        json={"role_ids": []},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# Tests: Modules
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_modules_default(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
) -> None:
    await client.post(
        "/api/v1/projects/",
        json={"name": "Module Test", "identifier": "module-test", "key": "MOD"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    resp = await client.get(
        "/api/v1/projects/MOD/modules/",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200, resp.text
    modules = resp.json()["modules"]
    # issue_tracking is enabled by default
    assert modules.get("issue_tracking") is True


@pytest.mark.asyncio
async def test_toggle_modules(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
) -> None:
    await client.post(
        "/api/v1/projects/",
        json={"name": "Toggle Modules", "identifier": "toggle-modules", "key": "TGM"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    resp = await client.patch(
        "/api/v1/projects/TGM/modules/",
        json={"modules": {"wiki": True, "time_tracking": True}},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200, resp.text
    modules = resp.json()["modules"]
    assert modules["wiki"] is True
    assert modules["time_tracking"] is True
    assert modules["issue_tracking"] is True  # still enabled

    # Now disable one
    resp2 = await client.patch(
        "/api/v1/projects/TGM/modules/",
        json={"modules": {"wiki": False}},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp2.status_code == 200, resp2.text
    assert resp2.json()["modules"]["wiki"] is False


# ---------------------------------------------------------------------------
# Tests: Permission enforcement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_admin_cannot_create_project(
    client: AsyncClient,
    db_session: AsyncSession,
    user_token: str,
) -> None:
    resp = await client.post(
        "/api/v1/projects/",
        json={"name": "No Perms", "identifier": "no-perms", "key": "NOP"},
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_non_member_cannot_access_private_project(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
    user_token: str,
) -> None:
    await client.post(
        "/api/v1/projects/",
        json={
            "name": "Private Project",
            "identifier": "private-project",
            "key": "PRV",
            "is_public": False,
        },
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    resp = await client.get(
        "/api/v1/projects/PRV/",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert resp.status_code == 404  # 404 not 403 — prevents enumeration


@pytest.mark.asyncio
async def test_non_member_cannot_edit_project(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
    user_token: str,
) -> None:
    await client.post(
        "/api/v1/projects/",
        json={"name": "Edit Guard", "identifier": "edit-guard", "key": "EDG"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    resp = await client.patch(
        "/api/v1/projects/EDG/",
        json={"name": "Hacked Name"},
        headers={"Authorization": f"Bearer {user_token}"},
    )
    # A private project the caller is not a member of is not found (ADR-0004).
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_member_with_manage_project_can_edit(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
    db_engine,
) -> None:
    """A non-admin user with 'manage_project' permission can edit the project."""
    # Create a manager role with manage_project permission
    # Use db_session (inside the rollback transaction) — NOT a separate session
    role = Role(name="ProjectManager", permissions=["manage_project"], builtin=0)
    user = UserFactory.build(login="pm_user", status="active")
    db_session.add(role)
    db_session.add(user)
    await db_session.flush()
    pm_user_id = user.id
    pm_role_id = role.id

    pm_token = await _login(client, "pm_user")

    # Admin creates project
    await client.post(
        "/api/v1/projects/",
        json={"name": "PM Project", "identifier": "pm-project", "key": "PMJ"},
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    # Admin adds pm_user as member with ProjectManager role
    await client.post(
        "/api/v1/projects/PMJ/members/",
        json={"user_id": pm_user_id, "role_ids": [pm_role_id]},
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    # pm_user can now edit
    resp = await client.patch(
        "/api/v1/projects/PMJ/",
        json={"name": "PM Updated Name"},
        headers={"Authorization": f"Bearer {pm_token}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "PM Updated Name"


@pytest.mark.asyncio
async def test_public_project_visible_to_non_member(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_token: str,
    user_token: str,
) -> None:
    await client.post(
        "/api/v1/projects/",
        json={"name": "Public Proj", "identifier": "public-proj", "key": "PUB", "is_public": True},
        headers={"Authorization": f"Bearer {admin_token}"},
    )

    resp = await client.get(
        "/api/v1/projects/PUB/",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Subproject depth limit (MAX_PROJECT_DEPTH = 5)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subproject_depth_limit_allows_up_to_max(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Creating subprojects up to MAX_PROJECT_DEPTH levels succeeds."""
    from specivo.core.constants import MAX_PROJECT_DEPTH

    admin = await _make_admin(db_session, login="depth_admin")
    token = await _login(client, admin.login)
    headers = {"Authorization": f"Bearer {token}"}

    # Create a chain: level1 -> level2 -> ... -> level MAX_PROJECT_DEPTH
    prev_key = None
    for i in range(1, MAX_PROJECT_DEPTH + 1):
        key = f"D{i:02d}"
        payload = {
            "name": f"Depth {i}",
            "identifier": f"depth-{i}",
            "key": key,
        }
        if prev_key:
            payload["parent_key"] = prev_key

        resp = await client.post("/api/v1/projects/", json=payload, headers=headers)
        assert resp.status_code == 201, f"Level {i} failed: {resp.text}"
        prev_key = key


@pytest.mark.asyncio
async def test_subproject_depth_limit_rejects_beyond_max(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Creating a subproject that would exceed MAX_PROJECT_DEPTH returns 422."""
    from specivo.core.constants import MAX_PROJECT_DEPTH

    admin = await _make_admin(db_session, login="depth_reject_admin")
    token = await _login(client, admin.login)
    headers = {"Authorization": f"Bearer {token}"}

    # Create a chain up to MAX_PROJECT_DEPTH
    prev_key = None
    for i in range(1, MAX_PROJECT_DEPTH + 1):
        key = f"R{i:02d}"
        payload = {
            "name": f"Reject {i}",
            "identifier": f"reject-{i}",
            "key": key,
        }
        if prev_key:
            payload["parent_key"] = prev_key

        resp = await client.post("/api/v1/projects/", json=payload, headers=headers)
        assert resp.status_code == 201, f"Level {i} failed: {resp.text}"
        prev_key = key

    # Try one more — should fail
    resp = await client.post(
        "/api/v1/projects/",
        json={
            "name": "Too Deep",
            "identifier": "too-deep",
            "key": "TDEEP",
            "parent_key": prev_key,
        },
        headers=headers,
    )
    assert resp.status_code == 422, f"Expected 422 but got {resp.status_code}: {resp.text}"
    data = resp.json()
    assert data["errors"][0]["code"] == "max_depth_exceeded"
    assert data["errors"][0]["details"]["max_depth"] == MAX_PROJECT_DEPTH


@pytest.mark.asyncio
async def test_subproject_depth_root_project_always_allowed(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Root projects (no parent) are never affected by the depth limit."""
    admin = await _make_admin(db_session, login="root_admin")
    token = await _login(client, admin.login)

    resp = await client.post(
        "/api/v1/projects/",
        json={"name": "Root A", "identifier": "root-a", "key": "ROOTA"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 201
    assert resp.json()["parent_key"] is None


async def _manager_of(db_session: AsyncSession, client: AsyncClient, key: str, login: str) -> tuple[User, str]:
    """A non-admin with the all-permissions Manager role in project *key*."""
    from specivo.models.member import Member, MemberRole
    from specivo.models.project import Project

    project = (await db_session.execute(select(Project).where(Project.key == key))).scalar_one()
    user = await _make_user(db_session, login=login, status="active")
    member = Member(user_id=user.id, project_id=project.id)
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=(await _make_role(db_session)).id))
    await db_session.commit()
    return user, await _login(client, login)


@pytest.mark.asyncio
async def test_a_manager_may_close_but_not_archive_or_unarchive(
    client: AsyncClient, db_session: AsyncSession, admin_token: str
) -> None:
    admin = {"Authorization": f"Bearer {admin_token}"}
    await client.post(
        "/api/v1/projects/", json={"name": "Status", "identifier": "status-p", "key": "STP"}, headers=admin
    )
    _user, token = await _manager_of(db_session, client, "STP", "stp_manager")
    auth = {"Authorization": f"Bearer {token}"}

    assert (await client.patch("/api/v1/projects/STP/", json={"status": 9}, headers=auth)).status_code == 422
    assert (await client.patch("/api/v1/projects/STP/", json={"status": 7}, headers=auth)).status_code == 422
    resp = await client.patch("/api/v1/projects/STP/", json={"status": 5}, headers=auth)
    assert resp.status_code == 200 and resp.json()["status"] == 5

    # Archived by an admin: only the admin unarchive action brings it back.
    assert (await client.post("/api/v1/admin/projects/STP/archive/", headers=admin)).status_code == 200
    assert (await client.patch("/api/v1/projects/STP/", json={"status": 1}, headers=admin)).status_code == 422


@pytest.mark.asyncio
async def test_admin_archive_and_unarchive_re_read_live_grants(
    client: AsyncClient, admin_token: str, realtime_recorder
) -> None:
    admin = {"Authorization": f"Bearer {admin_token}"}
    resp = await client.post(
        "/api/v1/projects/", json={"name": "Archive live", "identifier": "arc-live", "key": "ARL"}, headers=admin
    )
    project_id = resp.json()["id"]

    def access_changes() -> list[dict]:
        return [dict(e.payload) for e in realtime_recorder.flush() if e.type == "control.access_changed"]

    changed = [{"project_id": project_id}]
    access_changes()
    # Archiving an archived project changes nothing and sends nothing.
    for action, status, expected in (("archive", 9, changed), ("archive", 9, []), ("unarchive", 1, changed)):
        resp = await client.post(f"/api/v1/admin/projects/ARL/{action}/", headers=admin)
        assert resp.status_code == 200 and resp.json()["status"] == status
        assert access_changes() == expected


@pytest.mark.asyncio
async def test_a_manager_cannot_move_the_project_under_one_they_cannot_manage(
    client: AsyncClient, db_session: AsyncSession, admin_token: str
) -> None:
    admin = {"Authorization": f"Bearer {admin_token}"}
    for name, key in (("Mine", "MVM"), ("Hidden", "MVH"), ("Visible", "MVV")):
        resp = await client.post(
            "/api/v1/projects/", json={"name": name, "identifier": f"mv-{key.lower()}", "key": key}, headers=admin
        )
        assert resp.status_code == 201, resp.text
    ids = {p["key"]: p["id"] for p in (await client.get("/api/v1/projects/", headers=admin)).json()["items"]}
    user, token = await _manager_of(db_session, client, "MVM", "mv_manager")
    auth = {"Authorization": f"Bearer {token}"}

    # A private project they are no member of reads exactly like a missing id.
    hidden = await client.patch("/api/v1/projects/MVM/", json={"parent_id": ids["MVH"]}, headers=auth)
    missing = await client.patch("/api/v1/projects/MVM/", json={"parent_id": 987654}, headers=auth)
    assert (hidden.status_code, missing.status_code) == (404, 404)
    assert hidden.json()["errors"][0]["message"] == f"Parent project with id {ids['MVH']} not found"

    # A project they can see but not manage is refused.
    from specivo.models.member import Member, MemberRole
    from specivo.models.role import Role

    viewer = Role(name="MV Viewer", permissions=["view_issues"], builtin=0)
    db_session.add(viewer)
    await db_session.flush()
    member = Member(user_id=user.id, project_id=ids["MVV"])
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=viewer.id))
    await db_session.commit()
    resp = await client.patch("/api/v1/projects/MVM/", json={"parent_id": ids["MVV"]}, headers=auth)
    assert resp.status_code == 403, resp.text

    # An admin may still reparent.
    resp = await client.patch("/api/v1/projects/MVM/", json={"parent_id": ids["MVH"]}, headers=admin)
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_reply_by_email_project_override_requires_manage_project_and_is_audited(
    client: AsyncClient, db_session: AsyncSession, admin_token: str, user_token: str
) -> None:
    from specivo.models.project import Project
    from specivo.models.security_audit import SecurityAuditLog
    from specivo.services.security_audit_service import AuditEvent

    admin = {"Authorization": f"Bearer {admin_token}"}
    viewer = {"Authorization": f"Bearer {user_token}"}
    created = await client.post(
        "/api/v1/projects/",
        json={"name": "Reply mail", "identifier": "reply-mail-project", "key": "RMP", "is_public": True},
        headers=admin,
    )
    assert created.status_code == 201
    url = "/api/v1/projects/RMP/"
    manager, token = await _manager_of(db_session, client, "RMP", "reply_mail_manager")
    auth = {"Authorization": f"Bearer {token}"}

    assert (await client.get(url, headers=viewer)).json()["reply_by_email"] is None
    denied = await client.patch(url, json={"reply_by_email": True}, headers=viewer)
    assert denied.status_code == 403
    for patch_data, expected in (
        ({"reply_by_email": True}, True),
        ({"description": "Mail setting remains enabled"}, True),
        ({"reply_by_email": True}, True),
        ({"reply_by_email": False}, False),
        ({"reply_by_email": None}, None),
    ):
        response = await client.patch(url, json=patch_data, headers=auth)
        assert response.status_code == 200, response.text
        assert response.json()["reply_by_email"] is expected
        assert (await client.get(url, headers=auth)).json()["reply_by_email"] is expected

    project_id = created.json()["id"]
    stored = await db_session.scalar(select(Project.settings).where(Project.id == project_id))
    assert "reply_by_email" not in stored
    audit = (
        await db_session.scalars(
            select(SecurityAuditLog)
            .where(
                SecurityAuditLog.event_type == AuditEvent.PROJECT_REPLY_BY_EMAIL_CHANGED,
                SecurityAuditLog.project_id == project_id,
            )
            .order_by(SecurityAuditLog.id)
        )
    ).all()
    assert [(row.details["old"], row.details["new"]) for row in audit] == [(None, True), (True, False), (False, None)]
    assert all(row.user_id == manager.id and row.resource_id == project_id for row in audit)
