"""Integration tests for the Tags MCP tools.

Covers the vocabulary tools (_list_tags, _create_tag, _update_tag, _delete_tag)
and the unified entity tool (_tag) over issues and wiki pages, plus permission
enforcement and audit logging.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import ConflictError, PermissionDeniedError, ValidationError
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.schemas.issue import IssueCreate
from specivo.services.issue_service import IssueService
from specivo.services.wiki_service import WikiService
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.serial]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def status(db_session: AsyncSession):
    s = StatusFactory.build(name="New", position=1, category="backlog")
    db_session.add(s)
    await db_session.commit()
    await db_session.refresh(s)
    return s


@pytest_asyncio.fixture
async def tracker(db_session: AsyncSession, status):
    t = TrackerFactory.build(name="Bug", default_status_id=status.id)
    db_session.add(t)
    await db_session.commit()
    await db_session.refresh(t)
    return t


@pytest_asyncio.fixture
async def priority(db_session: AsyncSession):
    p = PriorityFactory.build(name="Normal", is_default=True, position=2)
    db_session.add(p)
    await db_session.commit()
    await db_session.refresh(p)
    return p


@pytest_asyncio.fixture
async def project(db_session: AsyncSession) -> Project:
    proj = ProjectFactory.build(key="MTAG", name="MCP Tag Test", is_public=True)
    db_session.add(proj)
    await db_session.flush()
    db_session.add_all([EnabledModule(project_id=proj.id, name=m) for m in ("issue_tracking", "wiki")])
    await db_session.commit()
    await db_session.refresh(proj)
    return proj


@pytest_asyncio.fixture
async def admin(db_session: AsyncSession) -> User:
    user = AdminUserFactory.build(login="mtag_admin", status="active")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest_asyncio.fixture
async def viewer(db_session: AsyncSession) -> User:
    user = UserFactory.build(login="mtag_viewer", status="active")
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest_asyncio.fixture
async def role_view_only(db_session: AsyncSession) -> Role:
    result = await db_session.execute(select(Role).where(Role.name == "MTagViewOnly"))
    existing = result.scalar_one_or_none()
    if existing:
        return existing
    role = Role(
        name="MTagViewOnly",
        position=13,
        permissions=["view_issues"],
        issues_visibility="default",
        builtin=0,
    )
    db_session.add(role)
    await db_session.commit()
    await db_session.refresh(role)
    return role


@pytest_asyncio.fixture
async def issue(db_session, project, tracker, priority, status, admin):
    svc = IssueService()
    created = await svc.create(
        db_session,
        project,
        IssueCreate(project_key=project.key, tracker_id=tracker.id, subject="MCP tag"),
        admin,
    )
    await db_session.commit()
    await db_session.refresh(created)
    return created


@pytest_asyncio.fixture
async def wiki_page(db_session, project, admin):
    page, _ = await WikiService().create_page(db_session, project.id, title="MCP Wiki Tag", text="body", author=admin)
    await db_session.commit()
    await db_session.refresh(page)
    return page


async def _add_member(db, project, user, role):
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.commit()


# ---------------------------------------------------------------------------
# Vocabulary tools
# ---------------------------------------------------------------------------


class TestTagVocabularyTools:
    async def test_create_list_update_delete(self, db_session, admin, project):
        from specivo.mcp.tools import _create_tag, _delete_tag, _list_tags, _update_tag

        result = await _create_tag(db_session, admin, project.key, "backend", "#4f9d6c")
        assert "Created tag 'backend'" in result

        listing = await _list_tags(db_session, admin, project.key)
        assert "backend" in listing
        assert "#4f9d6c" in listing

        # Resolve the tag id from the service to update it.
        from specivo.services.tag_service import TagService

        tag = await TagService().get_by_name(db_session, project.id, "backend")
        assert tag is not None

        upd = await _update_tag(db_session, admin, project.key, tag.id, "core", None)
        assert "Updated tag 'core'" in upd

        deleted = await _delete_tag(db_session, admin, project.key, tag.id)
        assert "Deleted tag 'core'" in deleted

    async def test_create_duplicate_returns_error(self, db_session, admin, project):
        from specivo.mcp.tools import _create_tag

        await _create_tag(db_session, admin, project.key, "dup", None)
        with pytest.raises(ConflictError, match="already exists"):
            await _create_tag(db_session, admin, project.key, "DUP", None)

    async def test_create_requires_manage_project(self, db_session, viewer, project, role_view_only):
        from specivo.mcp.tools import _create_tag

        await _add_member(db_session, project, viewer, role_view_only)
        with pytest.raises(PermissionDeniedError):
            await _create_tag(db_session, viewer, project.key, "nope", None)


# ---------------------------------------------------------------------------
# Entity tool: _tag
# ---------------------------------------------------------------------------


class TestTagEntityTool:
    async def test_add_get_remove_on_issue(self, db_session, admin, issue):
        from specivo.mcp.tools import _tag

        added = await _tag(db_session, admin, issue.display_key, "add", "urgent")
        assert "urgent" in added

        got = await _tag(db_session, admin, issue.display_key, "get")
        assert "urgent" in got

        removed = await _tag(db_session, admin, issue.display_key, "remove", "urgent")
        assert "urgent" in removed

        got = await _tag(db_session, admin, issue.display_key, "get")
        assert "(no tags)" in got

    async def test_set_replaces_full_list(self, db_session, admin, issue):
        from specivo.mcp.tools import _tag

        await _tag(db_session, admin, issue.display_key, "set", ["a", "b"])
        result = await _tag(db_session, admin, issue.display_key, "set", ["b", "c"])
        assert "added" in result and "removed" in result
        got = await _tag(db_session, admin, issue.display_key, "get")
        assert "b" in got and "c" in got and "a" not in got.split(": ", 1)[1].split(", ")

    @pytest.mark.parametrize(("op", "value"), [("add", "new"), ("set", []), ("remove", "keep")])
    async def test_viewer_cannot_change_issue_tags(
        self, db_session, admin, viewer, project, issue, role_view_only, op, value
    ):
        from specivo.mcp.tools import _tag

        await _tag(db_session, admin, issue.display_key, "add", "keep")
        await _add_member(db_session, project, viewer, role_view_only)
        with pytest.raises(PermissionDeniedError):
            await _tag(db_session, viewer, issue.display_key, op, value)
        assert await _tag(db_session, viewer, issue.display_key, "get") == f"{issue.display_key}: keep"

    async def test_viewer_without_view_wiki_cannot_read_wiki_tags(
        self, db_session, viewer, project, wiki_page, role_view_only
    ):
        from specivo.mcp.tools import _tag

        await _add_member(db_session, project, viewer, role_view_only)
        with pytest.raises(PermissionDeniedError):
            await _tag(db_session, viewer, f"wiki:{project.key}/{wiki_page.slug}", "get")
        # The same refusal for a slug that does not exist: no page enumeration.
        with pytest.raises(PermissionDeniedError):
            await _tag(db_session, viewer, f"wiki:{project.key}/no-such-page", "get")

    async def test_add_on_wiki(self, db_session, admin, project, wiki_page):
        from specivo.mcp.tools import _tag

        ref = f"wiki:{project.key}/{wiki_page.slug}"
        added = await _tag(db_session, admin, ref, "add", "docs")
        assert "docs" in added
        got = await _tag(db_session, admin, ref, "get")
        assert "docs" in got

    @pytest.mark.parametrize("op", ["add", "set", "remove"])
    async def test_too_many_names_is_a_tool_error(self, db_session, admin, issue, op):
        from specivo.mcp.tools import _tag

        with pytest.raises(ValueError, match="^at most 100 tag names per call$"):
            await _tag(db_session, admin, issue.display_key, op, [f"t{i}" for i in range(101)])
        assert await _tag(db_session, admin, issue.display_key, "get") == f"{issue.display_key}: (no tags)"

    @pytest.mark.parametrize("op", ["add", "set"])
    async def test_over_long_name_is_a_tool_error(self, db_session, admin, issue, op):
        from specivo.mcp.tools import _tag

        with pytest.raises(ValueError, match="^tag names must be at most 64 characters$"):
            await _tag(db_session, admin, issue.display_key, op, ["fine", "z" * 65])
        assert await _tag(db_session, admin, issue.display_key, "get") == f"{issue.display_key}: (no tags)"

    async def test_names_are_stripped_and_deduplicated(self, db_session, admin, issue):
        from specivo.mcp.tools import _tag

        result = await _tag(
            db_session, admin, issue.display_key, "add", ["  " + "x" * 64 + "  ", " Ops ", "ops", "OPS", "   "]
        )
        assert result.startswith("Added tags to"), result
        got = await _tag(db_session, admin, issue.display_key, "get")
        assert sorted(got.split(": ", 1)[1].split(", ")) == sorted(["Ops", "x" * 64])

    async def test_only_blank_names_is_still_a_missing_value(self, db_session, admin, issue):
        from specivo.mcp.tools import _tag

        with pytest.raises(ValidationError, match=r"^value \(tag name\) is required for add/remove$"):
            await _tag(db_session, admin, issue.display_key, "add", ["  ", ""])

    async def test_invalid_op_returns_error(self, db_session, admin, issue):
        from specivo.mcp.tools import _tag

        with pytest.raises(ValidationError, match="invalid op 'frobnicate'"):
            await _tag(db_session, admin, issue.display_key, "frobnicate", "x")

    async def test_add_writes_audit_log(self, db_session, admin, issue):
        from specivo.mcp.tools import _tag

        await _tag(db_session, admin, issue.display_key, "add", "tracked")
        rows = (
            (
                await db_session.execute(
                    only_own_audit_rows(select(SecurityAuditLog)).where(SecurityAuditLog.event_type == "tag_added")
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) >= 1
        assert rows[0].details.get("source") == "mcp"


# ---------------------------------------------------------------------------
# Tags surfaced in issue read tools (show_issue / list_issues)
# ---------------------------------------------------------------------------


class TestTagsInIssueResponses:
    """Tags must come back with the issue itself, not via a second _tag call."""

    async def test_show_issue_lists_tags(self, db_session, admin, issue):
        from specivo.mcp.tools import _show_issue, _tag

        await _tag(db_session, admin, issue.display_key, "set", ["urgent", "backend"])
        await db_session.commit()

        result = await _show_issue(db_session, admin, issue.display_key)
        assert "Tags: backend, urgent" in result

    async def test_show_issue_omits_tags_line_when_untagged(self, db_session, admin, issue):
        from specivo.mcp.tools import _show_issue

        result = await _show_issue(db_session, admin, issue.display_key)
        assert "Tags:" not in result

    async def test_show_issue_metadata_only_still_lists_tags(self, db_session, admin, issue):
        from specivo.mcp.tools import _show_issue, _tag

        await _tag(db_session, admin, issue.display_key, "add", "backend")
        await db_session.commit()

        result = await _show_issue(db_session, admin, issue.display_key, metadata_only=True)
        assert "Tags: backend" in result

    async def test_list_issues_shows_tags_per_issue(self, db_session, admin, project, tracker, priority, status, issue):
        from specivo.mcp.tools import _list_issues, _tag

        svc = IssueService()
        second = await svc.create(
            db_session,
            project,
            IssueCreate(project_key=project.key, tracker_id=tracker.id, subject="Second tagged"),
            admin,
        )
        third = await svc.create(
            db_session,
            project,
            IssueCreate(project_key=project.key, tracker_id=tracker.id, subject="Untagged one"),
            admin,
        )
        await db_session.commit()

        await _tag(db_session, admin, issue.display_key, "set", ["urgent", "backend"])
        await _tag(db_session, admin, second.display_key, "add", "docs")
        await db_session.commit()

        result = await _list_issues(db_session, admin, project_key=project.key, status="all")
        by_key = {
            line.split()[0]: line
            for line in (raw.strip() for raw in result.splitlines())
            if line.startswith(project.key + "-")
        }

        assert "[tags: backend, urgent]" in by_key[issue.display_key]
        assert "[tags: docs]" in by_key[second.display_key]
        # An untagged issue keeps the plain line format.
        assert "[tags:" not in by_key[third.display_key]
        assert by_key[third.display_key].endswith("Untagged one")
