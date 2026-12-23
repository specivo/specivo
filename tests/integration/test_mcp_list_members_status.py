"""MCP ``list_members``: the inactive marker follows the graph's rule (``entity_link_people.shows_status``).

A member who can no longer sign in is marked "(inactive: cannot be assigned)"
only for a reader who may list every user and, for an agent, whose person may
too. Every other reader sees the member listed without the marker, and
assigning them still fails with the usual error.

Every check reads as a non-admin member: admins see all users, so they prove nothing here.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError
from specivo.mcp.tools.lookups import _list_members
from specivo.models.role import USERS_VISIBILITY_ALL, USERS_VISIBILITY_MEMBERS, Role
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.api_key_service import ApiKeyService
from specivo.services.issue_assignees import CODE_INVALID_ASSIGNEE, check_assignee
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

MARKER = "(inactive: cannot be assigned)"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "LMS")


async def _person(db: AsyncSession, world: World, login: str, status: str = "active") -> User:
    user = UserFactory.build(login=login, display_name=login.title(), status="active")
    db.add(user)
    await db.commit()
    await grant(db, user, world.home, ["view_issues", "edit_issues"])
    user.status = status
    await db.commit()
    return user


async def _directory(db: AsyncSession, world: World, user: User, visibility: str) -> None:
    """Set the users visibility of the role ``grant`` gave *user* in the home project."""
    role = (await db.execute(select(Role).where(Role.name == f"role-{world.home.key}-{user.login}"))).scalar_one()
    role.users_visibility = visibility
    await db.commit()
    clear_role_cache(db)


def _line(text: str, login: str) -> str:
    return next(line for line in text.splitlines() if f"  {login}  " in line)


async def _as_agent(db: AsyncSession, world: World, agent: User) -> str:
    """``list_members`` of the home project, called by *agent* through its own key."""
    key, _raw = await ApiKeyService().create_key(db, user_id=agent.id, name=f"{agent.login}-key")
    await db.commit()
    tokens = acting_principal.start_context()
    try:
        acting_principal.activate(agent, key)
        return await _list_members(db, agent, world.home.key)
    finally:
        acting_principal.end_context(tokens)


@pytest.mark.parametrize(("visibility", "marked"), [(USERS_VISIBILITY_ALL, True), (USERS_VISIBILITY_MEMBERS, False)])
async def test_the_inactive_marker_is_shown_only_to_a_reader_who_may_list_every_user(
    db_session, world, visibility, marked
):
    db = db_session
    alex = await _person(db, world, "lms_alex", status="locked")
    bea = await _person(db, world, "lms_bea")
    cody = await _person(db, world, "lms_cody", status="deactivated")
    await _directory(db, world, bea, visibility)

    text = await _list_members(db, bea, world.home.key)

    # Both inactive members stay listed either way; only the marker differs.
    assert (MARKER in _line(text, alex.login)) is marked
    assert (MARKER in _line(text, cody.login)) is marked
    assert MARKER not in _line(text, bea.login)
    assert (MARKER in text) is marked


async def test_assigning_an_inactive_member_still_fails_where_the_marker_is_hidden(db_session, world):
    db = db_session
    alex = await _person(db, world, "lms_alex", status="locked")
    bea = await _person(db, world, "lms_bea")
    await _directory(db, world, bea, USERS_VISIBILITY_MEMBERS)

    assert MARKER not in await _list_members(db, bea, world.home.key)
    with pytest.raises(AppError) as exc:
        await check_assignee(db, world.home, alex.id, bea)
    assert exc.value.code == CODE_INVALID_ASSIGNEE

    # The refusal comes from Alex being inactive, not from Bea's directory.
    alex.status = "active"
    await db.commit()
    await check_assignee(db, world.home, alex.id, bea)


async def test_an_agent_sees_the_marker_only_when_its_person_may_list_every_user(db_session, world):
    db = db_session
    alex = await _person(db, world, "lms_alex")
    carol = await _person(db, world, "lms_carol", status="locked")
    bot = ServiceAccountFactory.build(login="lms_bot", status="active", works_for_id=alex.id)
    db.add(bot)
    await db.commit()
    await grant(db, bot, world.home, ["view_issues"])

    # The agent's own role lists every user, its person's does not: the marker stays hidden.
    await _directory(db, world, bot, USERS_VISIBILITY_ALL)
    await _directory(db, world, alex, USERS_VISIBILITY_MEMBERS)
    text = await _as_agent(db, world, bot)
    assert carol.login in text
    assert MARKER not in text

    await _directory(db, world, alex, USERS_VISIBILITY_ALL)
    assert MARKER in _line(await _as_agent(db, world, bot), carol.login)


async def test_an_agent_with_a_restricted_directory_of_its_own_sees_no_marker(db_session, world):
    db = db_session
    alex = await _person(db, world, "lms_alex")
    carol = await _person(db, world, "lms_carol", status="locked")
    bot = ServiceAccountFactory.build(login="lms_bot", status="active", works_for_id=alex.id)
    db.add(bot)
    await db.commit()
    await grant(db, bot, world.home, ["view_issues"])
    await _directory(db, world, bot, USERS_VISIBILITY_MEMBERS)

    text = await _as_agent(db, world, bot)
    assert carol.login in text
    assert MARKER not in text
