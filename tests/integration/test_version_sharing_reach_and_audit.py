"""Version sharing up the project tree needs the root's managers, and REST version writes leave audit rows.

World: a root project ``VSR`` with a child ``VSC``. ``kim`` manages versions
in the child only, ``lee`` in both. ``tree`` and ``hierarchy`` reach above the
child, so only ``lee`` may set them there; ``descendants`` and ``none`` stay
open to ``kim``, and keeping a value already set is allowed. Creating,
updating and deleting a version over REST writes ``version_created``,
``version_updated`` (with the sharing change) and ``version_deleted`` (with how
many issues, in other projects too, lost the version).
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member, MemberRole
from specivo.models.project import Project
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.models.version import Version
from specivo.services.permission_service import clear_role_cache
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory
from tests.factories.version import VersionFactory
from tests.integration.browser_session import token_headers

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


async def _manager(db: AsyncSession, user: User, *projects: Project) -> None:
    role = Role(name=f"VSR {user.login}", permissions=["view_issues", "manage_versions"], builtin=0)
    db.add(role)
    await db.flush()
    for project in projects:
        member = Member(user_id=user.id, project_id=project.id)
        db.add(member)
        await db.flush()
        db.add(MemberRole(member_id=member.id, role_id=role.id))


@pytest.fixture
async def tree(db_session: AsyncSession) -> tuple[Project, Project]:
    root = ProjectFactory.build(key="VSR", identifier="vsr", path="vsr", is_public=False)
    db_session.add(root)
    await db_session.flush()
    child = ProjectFactory.build(key="VSC", identifier="vsc", path="vsr.vsc", parent_id=root.id, is_public=False)
    db_session.add(child)
    kim = UserFactory.build(login="vsr_kim", status="active")
    lee = UserFactory.build(login="vsr_lee", status="active")
    db_session.add_all([kim, lee])
    await db_session.flush()
    await _manager(db_session, kim, child)
    await _manager(db_session, lee, root, child)
    await db_session.commit()
    clear_role_cache(db_session)
    return root, child


@pytest.mark.parametrize("sharing", ["tree", "hierarchy"])
async def test_sharing_up_the_tree_needs_manage_versions_in_the_root(
    client: AsyncClient, tree: tuple[Project, Project], sharing: str
) -> None:
    url = "/api/v1/projects/VSC/versions/"
    resp = await client.post(
        url, json={"name": "1.0", "sharing": sharing}, headers=await token_headers(client, "vsr_kim")
    )
    assert resp.status_code == 403, resp.text
    resp = await client.post(
        url, json={"name": "1.0", "sharing": sharing}, headers=await token_headers(client, "vsr_lee")
    )
    assert resp.status_code == 201, resp.text


async def test_kim_keeps_a_value_set_by_lee_and_may_narrow_it(
    client: AsyncClient, db_session: AsyncSession, tree: tuple[Project, Project]
) -> None:
    _root, child = tree
    version = VersionFactory.build(project_id=child.id, name="2.0", sharing="tree")
    db_session.add(version)
    await db_session.commit()
    kim = await token_headers(client, "vsr_kim")
    url = f"/api/v1/projects/VSC/versions/{version.id}/"
    resp = await client.patch(url, json={"name": "2.0.1", "sharing": "tree"}, headers=kim)
    assert resp.status_code == 200, resp.text
    resp = await client.patch(url, json={"sharing": "descendants"}, headers=kim)
    assert resp.status_code == 200, resp.text
    resp = await client.patch(url, json={"sharing": "hierarchy"}, headers=kim)
    assert resp.status_code == 403, resp.text


async def test_rest_version_writes_are_audited(
    client: AsyncClient, db_session: AsyncSession, tree: tuple[Project, Project]
) -> None:
    _root, child = tree
    kim = await token_headers(client, "vsr_kim")
    created = await client.post("/api/v1/projects/VSC/versions/", json={"name": "3.0"}, headers=kim)
    assert created.status_code == 201, created.text
    version_id = created.json()["id"]
    url = f"/api/v1/projects/VSC/versions/{version_id}/"
    assert (await client.patch(url, json={"sharing": "descendants"}, headers=kim)).status_code == 200
    assert (await client.delete(url, headers=kim)).status_code == 204
    assert await db_session.get(Version, version_id) is None

    rows = list(
        await db_session.scalars(
            only_own_audit_rows(
                select(SecurityAuditLog)
                .where(SecurityAuditLog.resource_type == "version", SecurityAuditLog.resource_id == version_id)
                .order_by(SecurityAuditLog.id)
            )
        )
    )
    assert [r.event_type for r in rows] == ["version_created", "version_updated", "version_deleted"]
    assert {r.project_id for r in rows} == {child.id}
    assert rows[1].details["sharing_from"] == "none" and rows[1].details["sharing_to"] == "descendants"
    assert rows[2].details["issues_cleared"] == 0 and rows[2].details["other_projects_issues_cleared"] == 0
