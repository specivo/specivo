"""Version sharing up the project tree needs the root's managers, and REST version writes leave audit rows.

World: a root project ``VSR`` with a child ``VSC``. ``kim`` manages versions
in the child only, ``lee`` in both. ``tree`` and ``hierarchy`` reach above the
child, so only ``lee`` may set them there; ``descendants`` and ``none`` stay
open to ``kim``, and keeping a value already set is allowed. Creating,
updating and deleting a version over REST writes ``version_created``,
``version_updated`` (with the sharing change) and ``version_deleted`` (with how
many issues, in other projects too, lost the version). Moving the child under
another root narrows its ``tree`` versions to ``descendants`` unless the mover
manages versions in the new root.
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


async def _mover(db: AsyncSession, login: str, permissions: dict[Project, list[str]]) -> None:
    user = UserFactory.build(login=login, status="active")
    db.add(user)
    await db.flush()
    for project, perms in permissions.items():
        role = Role(name=f"VSR {login} {project.key}", permissions=perms, builtin=0)
        member = Member(user_id=user.id, project_id=project.id)
        db.add_all([role, member])
        await db.flush()
        db.add(MemberRole(member_id=member.id, role_id=role.id))


@pytest.mark.parametrize(("may_share_there", "expected"), [(False, "descendants"), (True, "tree")])
async def test_moving_a_project_under_another_root_narrows_its_tree_shared_versions(
    client: AsyncClient, db_session: AsyncSession, tree: tuple[Project, Project], may_share_there: bool, expected: str
) -> None:
    """Root-reaching sharing is not carried into a tree whose version managers never allowed it."""
    _root, child = tree
    other = ProjectFactory.build(key="VSX", identifier="vsx", path="vsx", is_public=False)
    db_session.add(other)
    await db_session.flush()
    there = ["view_issues", "manage_project"] + (["manage_versions"] if may_share_there else [])
    await _mover(db_session, "vsr_mover", {child: ["view_issues", "manage_project"], other: there})
    version = VersionFactory.build(project_id=child.id, name="4.0", sharing="tree")
    db_session.add(version)
    await db_session.commit()
    clear_role_cache(db_session)
    version_id = version.id

    resp = await client.patch(
        "/api/v1/projects/VSC/", json={"parent_id": other.id}, headers=await token_headers(client, "vsr_mover")
    )
    assert resp.status_code == 200, resp.text
    stored = await db_session.scalar(
        select(Version).where(Version.id == version_id).execution_options(populate_existing=True)
    )
    assert stored is not None and stored.sharing == expected
    rows = list(
        await db_session.scalars(
            only_own_audit_rows(
                select(SecurityAuditLog).where(
                    SecurityAuditLog.resource_type == "version", SecurityAuditLog.resource_id == version_id
                )
            )
        )
    )
    if may_share_there:
        assert rows == []
    else:
        assert [(r.event_type, r.details["reason"], r.details["sharing_from"]) for r in rows] == [
            ("version_updated", "project_moved", "tree")
        ]


async def test_a_move_or_rename_touches_only_its_own_subtree_when_labels_hold_underscores(
    client: AsyncClient, db_session: AsyncSession, tree: tuple[Project, Project]
) -> None:
    """``vsu_one`` moves and is renamed; ``vsuxone.kid`` (which ``LIKE 'vsu_one.%'`` would match) is left alone."""
    from specivo.services.project_service import ProjectService

    _root, _child = tree
    moved = ProjectFactory.build(key="VSU", identifier="vsu-one", path="vsu_one", is_public=False)
    lookalike = ProjectFactory.build(key="VSL", identifier="vsuxone", path="vsuxone", is_public=False)
    target = ProjectFactory.build(key="VST", identifier="vst", path="vst", is_public=False)
    db_session.add_all([moved, lookalike, target])
    await db_session.flush()
    kid = ProjectFactory.build(key="VSK", identifier="kid", path="vsuxone.kid", parent_id=lookalike.id, is_public=False)
    db_session.add(kid)
    await db_session.flush()
    await _mover(
        db_session, "vsu_mover", {moved: ["view_issues", "manage_project"], target: ["view_issues", "manage_project"]}
    )
    version = VersionFactory.build(project_id=kid.id, name="5.0", sharing="tree")
    db_session.add(version)
    await db_session.commit()
    clear_role_cache(db_session)
    kid_id, version_id, moved_id = kid.id, version.id, moved.id

    async def fresh(model: type, ident: int):
        return await db_session.scalar(select(model).where(model.id == ident).execution_options(populate_existing=True))

    # Renaming rewrites the project's own subtree only.
    admin = UserFactory.build(login="vsu_admin", status="active", is_admin=True)
    db_session.add(admin)
    await db_session.flush()
    await ProjectService().rename(db_session, await fresh(Project, moved_id), None, "vsu-two", admin)
    await db_session.commit()
    assert (await fresh(Project, moved_id)).path == "vsu_two"
    assert (await fresh(Project, kid_id)).path == "vsuxone.kid"
    await ProjectService().rename(db_session, await fresh(Project, moved_id), None, "vsu-one", admin)
    await db_session.commit()

    # Moving rewrites its own subtree only, and narrows only its own versions.
    resp = await client.patch(
        "/api/v1/projects/VSU/", json={"parent_id": target.id}, headers=await token_headers(client, "vsu_mover")
    )
    assert resp.status_code == 200, resp.text
    assert (await fresh(Project, moved_id)).path == "vst.vsu_one"
    assert (await fresh(Project, kid_id)).path == "vsuxone.kid"
    assert (await fresh(Version, version_id)).sharing == "tree"


async def test_a_shared_version_other_projects_issues_use_is_not_deleted(
    client: AsyncClient, db_session: AsyncSession, tree: tuple[Project, Project]
) -> None:
    from tests.factories.issue import IssueFactory
    from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory

    root, child = tree
    status = StatusFactory.build(name="VSR New", position=1, category="backlog")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="VSR Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="VSR Normal", position=1, is_default=True)
    author = UserFactory.build(login="vsr_author", status="active")
    version = VersionFactory.build(project_id=root.id, name="6.0", sharing="descendants")
    db_session.add_all([tracker, priority, author, version])
    await db_session.flush()
    issue = IssueFactory.build(
        project_id=child.id,
        project_key=child.key,
        sequence_number=1,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=author.id,
        fixed_version_id=version.id,
        subject="Uses the shared version",
    )
    db_session.add(issue)
    await db_session.commit()
    version_id = version.id
    resp = await client.delete(
        f"/api/v1/projects/VSR/versions/{version_id}/", headers=await token_headers(client, "vsr_lee")
    )
    assert resp.status_code == 409, resp.text
    assert await db_session.get(Version, version_id) is not None
