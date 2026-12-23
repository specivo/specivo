"""Module-aware permission checks: ``module_access``, ``check_module_permission`` and
``projects_granting(..., module=)``.

The matrix: module on or off x permission held or not x member, admin,
signed-in non-member and anonymous visitor of a public project, plus a
project-limited admin key and permissions whose group has no module. Every
answer of the set form must equal the single-project form.
"""

from __future__ import annotations

import pytest
from sqlalchemy import delete, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions
from specivo.services.anonymous_user_service import get_anonymous_user
from specivo.services.api_key_scope import ProjectScope, bound_scope
from specivo.services.permission_catalogue import PERMISSION_GROUPS, PERMISSION_MODULES
from specivo.services.permission_service import (
    ModuleAccess,
    Permission,
    check_module_permission,
    check_permission,
    clear_role_cache,
    is_module_enabled,
    module_access,
    permission_module,
    projects_granting,
    projects_with_module,
)
from specivo.services.project_service import ProjectService
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, UserFactory

pytestmark = pytest.mark.service


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------


async def _project(db: AsyncSession, key: str, *, public: bool = False, modules: tuple[str, ...] = ()) -> Project:
    project = ProjectFactory.build(key=key, name=f"{key} project", is_public=public, modules=())
    db.add(project)
    await db.flush()
    for module in modules:
        db.add(EnabledModule(project_id=project.id, name=module))
    await db.commit()
    return project


async def _user(db: AsyncSession, login: str, *, admin: bool = False) -> User:
    user = (AdminUserFactory if admin else UserFactory).build(login=login, status="active")
    db.add(user)
    await db.commit()
    return user


async def _grant(db: AsyncSession, user: User, project: Project, permissions: list[str]) -> None:
    role = Role(name=f"mp-{project.key}-{user.login}", permissions=permissions, builtin=0, issues_visibility="default")
    db.add(role)
    await db.flush()
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.commit()
    clear_role_cache(db)


async def _module_off(db: AsyncSession, project: Project, module: str = "wiki") -> None:
    await db.execute(delete(EnabledModule).where(EnabledModule.project_id == project.id, EnabledModule.name == module))
    await db.commit()


async def _answers(db: AsyncSession, user: User, project: Project, permission: Permission) -> tuple:
    """(module_access, check_module_permission, project in projects_granting(module=True), check_permission)."""
    access = await module_access(db, user, project.id, permission)
    single = await check_module_permission(db, user, project.id, permission)
    in_set = project.id in await projects_granting(db, user, [project], permission, module=True)
    assert single == in_set == (access is ModuleAccess.GRANTED)
    return access, await check_permission(user, project.id, permission, db)


# ---------------------------------------------------------------------------
# The module of a permission
# ---------------------------------------------------------------------------


def test_every_permission_has_its_groups_module() -> None:
    assert set(PERMISSION_MODULES) == {p.value for p in Permission}
    for group in PERMISSION_GROUPS:
        for info in group.permissions:
            assert permission_module(info.key) == group.module


def test_known_modules_of_permissions() -> None:
    assert permission_module(Permission.VIEW_WIKI) == "wiki"
    assert permission_module(Permission.MANAGE_WIKI) == "wiki"
    assert permission_module("delete_wiki_pages") == "wiki"
    assert permission_module(Permission.VIEW_ISSUES) == "issue_tracking"
    assert permission_module(Permission.LOG_TIME) == "time_tracking"
    assert permission_module(Permission.MANAGE_PROJECT) is None


def test_an_unknown_permission_has_no_silent_module() -> None:
    with pytest.raises(ValueError, match="Unknown permission"):
        permission_module("view_wikki")


# ---------------------------------------------------------------------------
# The matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("permission", [Permission.VIEW_WIKI, Permission.MANAGE_WIKI])
async def test_member_with_and_without_the_permission(db_session, permission):
    project = await _project(db_session, "MPMEM", modules=("wiki", "issue_tracking"))
    holder = await _user(db_session, "mp_holder")
    lacking = await _user(db_session, "mp_lacking")
    await _grant(db_session, holder, project, ["view_wiki", "manage_wiki"])
    await _grant(db_session, lacking, project, ["view_issues"])

    assert await _answers(db_session, holder, project, permission) == (ModuleAccess.GRANTED, True)
    assert await _answers(db_session, lacking, project, permission) == (ModuleAccess.DENIED, False)

    await _module_off(db_session, project)

    # The role still grants it (check_permission ignores modules); the module refuses it.
    assert await _answers(db_session, holder, project, permission) == (ModuleAccess.MODULE_DISABLED, True)
    assert await _answers(db_session, lacking, project, permission) == (ModuleAccess.MODULE_DISABLED, False)


async def test_admin_bypasses_roles_but_not_a_disabled_module(db_session):
    project = await _project(db_session, "MPADM", modules=("wiki",))
    admin = await _user(db_session, "mp_admin", admin=True)
    assert await _answers(db_session, admin, project, Permission.VIEW_WIKI) == (ModuleAccess.GRANTED, True)

    await _module_off(db_session, project)

    assert await _answers(db_session, admin, project, Permission.VIEW_WIKI) == (ModuleAccess.MODULE_DISABLED, True)


async def test_a_project_limited_admin_key_reaches_only_its_projects(db_session):
    inside = await _project(db_session, "MPIN", modules=("wiki",))
    outside = await _project(db_session, "MPOUT", modules=("wiki",))
    admin = await _user(db_session, "mp_limited_admin", admin=True)
    with bound_scope(ProjectScope(frozenset({inside.id}))):
        assert await _answers(db_session, admin, inside, Permission.VIEW_WIKI) == (ModuleAccess.GRANTED, True)
        assert await _answers(db_session, admin, outside, Permission.VIEW_WIKI) == (ModuleAccess.DENIED, False)
        assert await projects_granting(db_session, admin, [inside, outside], Permission.VIEW_WIKI, module=True) == {
            inside.id
        }


async def test_private_project_non_member_is_denied(db_session):
    project = await _project(db_session, "MPPRIV", modules=("wiki",))
    stranger = await _user(db_session, "mp_stranger")
    assert await _answers(db_session, stranger, project, Permission.VIEW_WIKI) == (ModuleAccess.DENIED, False)


async def test_anonymous_and_signed_in_non_member_on_a_public_project(db_session):
    project = await _project(db_session, "MPPUB", public=True, modules=("wiki",))
    admin = await _user(db_session, "mp_switch_admin", admin=True)
    passer_by = await _user(db_session, "mp_passer_by")
    anonymous = await get_anonymous_user(db_session)
    assert anonymous is not None
    await set_anonymous_permissions(db_session, project, [Permission.VIEW_WIKI], admin)
    await set_anonymous_access_enabled(db_session, True, admin, confirmed_projects=[project.key])
    await db_session.commit()

    for user in (anonymous, passer_by):
        assert await _answers(db_session, user, project, Permission.VIEW_WIKI) == (ModuleAccess.GRANTED, True)
    # Beyond the anonymous ceiling, whatever the module.
    assert await _answers(db_session, anonymous, project, Permission.MANAGE_WIKI) == (ModuleAccess.DENIED, False)

    await _module_off(db_session, project)

    for user in (anonymous, passer_by):
        assert await _answers(db_session, user, project, Permission.VIEW_WIKI) == (
            ModuleAccess.MODULE_DISABLED,
            True,
        )


async def test_a_permission_without_a_module_is_check_permission(db_session):
    bare = await _project(db_session, "MPBARE")  # no modules at all
    manager = await _user(db_session, "mp_manager")
    other = await _user(db_session, "mp_other")
    await _grant(db_session, manager, bare, ["manage_project"])
    await _grant(db_session, other, bare, ["view_issues"])
    assert await _answers(db_session, manager, bare, Permission.MANAGE_PROJECT) == (ModuleAccess.GRANTED, True)
    assert await _answers(db_session, other, bare, Permission.MANAGE_PROJECT) == (ModuleAccess.DENIED, False)


async def test_an_explicit_module_overrides_the_catalogue(db_session):
    project = await _project(db_session, "MPEXP", modules=("wiki",))
    manager = await _user(db_session, "mp_explicit")
    await _grant(db_session, manager, project, ["manage_project"])
    assert await check_module_permission(db_session, manager, project.id, Permission.MANAGE_PROJECT)
    assert (
        await module_access(db_session, manager, project.id, Permission.MANAGE_PROJECT, module="time_tracking")
        is ModuleAccess.MODULE_DISABLED
    )
    assert await projects_granting(db_session, manager, [project], Permission.MANAGE_PROJECT, module="wiki") == {
        project.id
    }
    assert (
        await projects_granting(db_session, manager, [project], Permission.MANAGE_PROJECT, module="time_tracking")
        == set()
    )


# ---------------------------------------------------------------------------
# The set form
# ---------------------------------------------------------------------------


async def test_projects_granting_narrows_only_when_asked(db_session):
    wiki_on = await _project(db_session, "MPON", modules=("wiki",))
    wiki_off = await _project(db_session, "MPOFF", modules=("issue_tracking",))
    reader = await _user(db_session, "mp_reader")
    admin = await _user(db_session, "mp_set_admin", admin=True)
    for project in (wiki_on, wiki_off):
        await _grant(db_session, reader, project, ["view_issues", "view_wiki"])

    for user in (reader, admin):
        both = {wiki_on.id, wiki_off.id}
        assert await projects_granting(db_session, user, [wiki_on, wiki_off], Permission.VIEW_WIKI) == both
        assert (
            await projects_granting(db_session, user, [wiki_on, wiki_off], Permission.VIEW_WIKI, module=False) == both
        )
        assert await projects_granting(db_session, user, [wiki_on, wiki_off], Permission.VIEW_WIKI, module=True) == {
            wiki_on.id
        }
        # view_issues depends on issue_tracking, which only the second project has.
        assert await projects_granting(db_session, user, [wiki_on, wiki_off], Permission.VIEW_ISSUES, module=True) == {
            wiki_off.id
        }
    assert await projects_granting(db_session, reader, [], Permission.VIEW_WIKI, module=True) == set()


async def test_module_lookups(db_session):
    on = await _project(db_session, "MPLKON", modules=("wiki", "time_tracking"))
    off = await _project(db_session, "MPLKOFF", modules=("time_tracking",))
    assert await is_module_enabled(db_session, on.id, "wiki")
    assert not await is_module_enabled(db_session, off.id, "wiki")
    assert not await is_module_enabled(db_session, -1, "wiki")
    assert await projects_with_module(db_session, [on.id, off.id], "wiki") == {on.id}
    assert await projects_with_module(db_session, [on.id, off.id], "time_tracking") == {on.id, off.id}
    assert await projects_with_module(db_session, [], "wiki") == set()


async def test_an_empty_module_name_is_refused_everywhere(db_session):
    project = await _project(db_session, "MPEMPTY", modules=("wiki",))
    admin = await _user(db_session, "mp_empty_admin", admin=True)
    with pytest.raises(ValueError, match="must not be empty"):
        await projects_granting(db_session, admin, [project], Permission.VIEW_WIKI, module="")
    with pytest.raises(ValueError, match="must not be empty"):
        await module_access(db_session, admin, project.id, Permission.VIEW_WIKI, module="")


async def test_module_true_for_a_permission_without_a_module_does_not_narrow(db_session):
    bare = await _project(db_session, "MPNOMOD")
    manager = await _user(db_session, "mp_nomod")
    await _grant(db_session, manager, bare, ["manage_project"])
    assert await projects_granting(db_session, manager, [bare], Permission.MANAGE_PROJECT, module=True) == {bare.id}


# ---------------------------------------------------------------------------
# Per-session caching
# ---------------------------------------------------------------------------


async def test_module_answers_are_read_once_and_follow_the_sessions_own_changes(db_session):
    on = await _project(db_session, "MPCAON", modules=("wiki",))
    off = await _project(db_session, "MPCAOFF", modules=("issue_tracking",))
    ids = [on.id, off.id]
    with recorded_statements(db_session) as statements:
        assert await projects_with_module(db_session, ids, "wiki") == {on.id}
        assert await projects_with_module(db_session, ids, "wiki") == {on.id}
        assert await projects_with_module(db_session, [off.id], "wiki") == set()
    assert len(statements) == 1, statements

    # Added but not flushed: the cache is bypassed; flushed: it is dropped.
    added = EnabledModule(project_id=off.id, name="wiki")
    db_session.add(added)
    assert await projects_with_module(db_session, ids, "wiki") == {on.id, off.id}
    await db_session.flush()
    assert await projects_with_module(db_session, ids, "wiki") == {on.id, off.id}

    # Deleted through the session, before and after the flush.
    await db_session.delete(added)
    assert await projects_with_module(db_session, ids, "wiki") == {on.id}
    await db_session.flush()
    assert await projects_with_module(db_session, ids, "wiki") == {on.id}

    # A DELETE statement, with no commit after it.
    await db_session.execute(delete(EnabledModule).where(EnabledModule.project_id == on.id))
    assert await projects_with_module(db_session, ids, "wiki") == set()

    # A savepoint that turned the module on and was rolled back.
    savepoint = await db_session.begin_nested()
    db_session.add(EnabledModule(project_id=on.id, name="wiki"))
    await db_session.flush()
    assert await projects_with_module(db_session, ids, "wiki") == {on.id}
    await savepoint.rollback()
    assert await projects_with_module(db_session, ids, "wiki") == set()


async def test_one_read_answers_every_module_of_a_project(db_session):
    # The sidebar asks about meetings on a page that asked about issue tracking already: no second read.
    on = await _project(db_session, "MPCAALL", modules=("issue_tracking", "meetings"))
    bare = await _project(db_session, "MPCANONE")
    with recorded_statements(db_session) as statements:
        assert await is_module_enabled(db_session, on.id, "issue_tracking")
        assert await is_module_enabled(db_session, on.id, "meetings")
        assert not await is_module_enabled(db_session, on.id, "wiki")
        assert await projects_with_module(db_session, [on.id], "meetings") == {on.id}
    assert len(statements) == 1, statements
    with recorded_statements(db_session) as statements:
        assert not await is_module_enabled(db_session, bare.id, "wiki")
        assert await projects_with_module(db_session, [on.id, bare.id], "issue_tracking") == {on.id}
    assert len(statements) == 1, statements


async def test_a_module_switched_off_and_committed_is_off_at_the_next_read(db_session):
    project = await _project(db_session, "MPCAOFFC", modules=("issue_tracking", "wiki"))
    assert await projects_with_module(db_session, [project.id], "wiki") == {project.id}

    await ProjectService().toggle_module(db_session, project, "wiki", enabled=False)
    await db_session.commit()
    assert await projects_with_module(db_session, [project.id], "wiki") == set()

    await ProjectService().toggle_module(db_session, project, "wiki", enabled=True)
    await db_session.commit()
    assert await projects_with_module(db_session, [project.id], "wiki") == {project.id}


async def test_a_commit_that_wrote_no_module_keeps_the_answers(db_session):
    project = await _project(db_session, "MPCAKEEP", modules=("wiki",))
    assert await projects_with_module(db_session, [project.id], "wiki") == {project.id}
    await _user(db_session, "mp_cache_keep")  # an unrelated write, committed
    with recorded_statements(db_session) as statements:
        assert await projects_with_module(db_session, [project.id], "wiki") == {project.id}
    assert statements == []


async def test_a_commit_after_a_module_write_starts_over_even_past_a_rolled_back_savepoint(db_session):
    project = await _project(db_session, "MPCASAVE", modules=("issue_tracking", "wiki"))
    await ProjectService().toggle_module(db_session, project, "wiki", enabled=False)
    assert await projects_with_module(db_session, [project.id], "wiki") == set()
    savepoint = await db_session.begin_nested()
    await savepoint.rollback()
    assert await projects_with_module(db_session, [project.id], "wiki") == set()
    await db_session.commit()
    with recorded_statements(db_session) as statements:
        assert await projects_with_module(db_session, [project.id], "wiki") == set()
    assert len(statements) == 1, statements


async def test_a_delete_statement_then_a_commit_is_read_afresh(db_session):
    project = await _project(db_session, "MPCADELC", modules=("wiki",))
    assert await projects_with_module(db_session, [project.id], "wiki") == {project.id}
    await db_session.execute(delete(EnabledModule).where(EnabledModule.project_id == project.id))
    assert await projects_with_module(db_session, [project.id], "wiki") == set()  # cached again
    await db_session.commit()
    with recorded_statements(db_session) as statements:
        assert await projects_with_module(db_session, [project.id], "wiki") == set()
    assert len(statements) == 1, statements


async def test_a_write_statement_on_another_table_keeps_the_answers_past_the_commit(db_session):
    project = await _project(db_session, "MPCAOTHER", modules=("wiki",))
    assert await projects_with_module(db_session, [project.id], "wiki") == {project.id}
    await db_session.execute(update(Project).where(Project.id == project.id).values(description="Renamed"))
    await db_session.commit()
    with recorded_statements(db_session) as statements:
        assert await projects_with_module(db_session, [project.id], "wiki") == {project.id}
    assert statements == []


async def test_a_raw_sql_write_or_a_project_delete_statement_drops_the_answers(db_session):
    project = await _project(db_session, "MPCARAW", modules=("wiki",))
    assert await projects_with_module(db_session, [project.id], "wiki") == {project.id}
    await db_session.execute(text("DELETE FROM enabled_modules WHERE project_id = :id"), {"id": project.id})
    assert await projects_with_module(db_session, [project.id], "wiki") == set()

    gone = await _project(db_session, "MPCAGONE", modules=("wiki",))
    assert await projects_with_module(db_session, [gone.id], "wiki") == {gone.id}
    await db_session.execute(delete(Project).where(Project.id == gone.id))  # its modules go by cascade
    assert await projects_with_module(db_session, [gone.id], "wiki") == set()

    aliased = await _project(db_session, "MPCAALIAS", modules=("wiki",))
    assert await projects_with_module(db_session, [aliased.id], "wiki") == {aliased.id}
    modules = EnabledModule.__table__.alias("em")
    await db_session.execute(delete(modules).where(modules.c.project_id == aliased.id))
    assert await projects_with_module(db_session, [aliased.id], "wiki") == set()


async def test_a_project_deleted_through_the_session_takes_its_answers_with_it(db_session):
    project = await _project(db_session, "MPCAORMDEL", modules=("wiki",))
    assert await projects_with_module(db_session, [project.id], "wiki") == {project.id}
    await db_session.delete(project)
    await db_session.flush()
    assert await projects_with_module(db_session, [project.id], "wiki") == set()
    await db_session.commit()
    with recorded_statements(db_session) as statements:
        assert await projects_with_module(db_session, [project.id], "wiki") == set()
    assert len(statements) == 1, statements


async def test_a_failed_flush_in_a_savepoint_keeps_the_outer_module_write(db_session):
    project = await _project(db_session, "MPCAFAIL", modules=("issue_tracking", "wiki"))
    await ProjectService().toggle_module(db_session, project, "wiki", enabled=False)
    assert await projects_with_module(db_session, [project.id], "wiki") == set()
    savepoint = await db_session.begin_nested()
    db_session.add(EnabledModule(project_id=project.id, name="issue_tracking"))  # a duplicate
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await savepoint.rollback()
    assert await projects_with_module(db_session, [project.id], "wiki") == set()
    await db_session.commit()
    with recorded_statements(db_session) as statements:
        assert await projects_with_module(db_session, [project.id], "wiki") == set()
    assert len(statements) == 1, statements


async def test_projects_granting_reuses_the_memberships_and_skips_the_anonymous_switch(db_session):
    """A member of private projects: one membership read for every permission, no settings read."""
    first = await _project(db_session, "MPCAPR1", modules=("wiki",))
    second = await _project(db_session, "MPCAPR2", modules=("wiki",))
    reader = await _user(db_session, "mp_cache_reader")
    await _grant(db_session, reader, first, ["view_issues", "view_wiki"])
    await _grant(db_session, reader, second, ["view_issues"])
    projects = [first, second]
    with recorded_statements(db_session) as statements:
        assert await projects_granting(db_session, reader, projects, Permission.VIEW_WIKI, module=True) == {first.id}
        assert await projects_granting(db_session, reader, projects, Permission.VIEW_ISSUES) == {first.id, second.id}
        assert await projects_granting(db_session, reader, projects, Permission.VIEW_WIKI) == {first.id}
        assert await check_permission(reader, second.id, Permission.VIEW_ISSUES, db_session)
    assert sum("FROM members" in s for s in statements) == 1, statements
    assert not any("FROM settings" in s for s in statements), statements


async def test_projects_granting_matches_check_permission_for_roleless_and_group_members(db_session):
    """A membership with no roles denies (no Non member fallback); a group's membership grants."""
    from sqlalchemy import select

    from specivo.models.role import RoleBuiltin
    from specivo.models.user_group import UserGroup, UserGroupMember

    public = await _project(db_session, "MPCAPUB", public=True, modules=("wiki",))
    non_member = (await db_session.execute(select(Role).where(Role.builtin == RoleBuiltin.NON_MEMBER))).scalar_one()
    non_member.permissions = [*(non_member.permissions or []), "view_wiki"]
    roleless = await _user(db_session, "mp_cache_roleless")
    db_session.add(Member(user_id=roleless.id, project_id=public.id))
    via_group = await _user(db_session, "mp_cache_grouped")
    group = UserGroup(name="mp-cache-group")
    db_session.add(group)
    await db_session.flush()
    db_session.add(UserGroupMember(group_id=group.id, user_id=via_group.id))
    group_member = Member(group_id=group.id, project_id=public.id)
    role = Role(name="mp-cache-group-role", permissions=["view_wiki"], builtin=0, issues_visibility="default")
    db_session.add_all([group_member, role])
    await db_session.flush()
    db_session.add(MemberRole(member_id=group_member.id, role_id=role.id))
    await db_session.commit()
    clear_role_cache(db_session)

    for user, expected in ((roleless, set()), (via_group, {public.id})):
        assert await projects_granting(db_session, user, [public], Permission.VIEW_WIKI, module=True) == expected
        assert await check_permission(user, public.id, Permission.VIEW_WIKI, db_session) == bool(expected)


async def test_a_rolled_back_membership_is_forgotten(db_session):
    project = await _project(db_session, "MPCARB", modules=("wiki",))
    reader = await _user(db_session, "mp_cache_rollback")
    savepoint = await db_session.begin_nested()
    role = Role(name="mp-cache-rollback", permissions=["view_wiki"], builtin=0, issues_visibility="default")
    member = Member(user_id=reader.id, project_id=project.id)
    db_session.add_all([role, member])
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=role.id))
    await db_session.flush()
    clear_role_cache(db_session)
    assert await projects_granting(db_session, reader, [project], Permission.VIEW_WIKI) == {project.id}
    await savepoint.rollback()
    assert await projects_granting(db_session, reader, [project], Permission.VIEW_WIKI) == set()
    assert not await check_permission(reader, project.id, Permission.VIEW_WIKI, db_session)
