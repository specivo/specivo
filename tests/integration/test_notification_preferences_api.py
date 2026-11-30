"""``GET`` and ``PUT /api/v1/notification-preferences/`` and the settings card on ``/my/preferences/``.

Covers the document shape and defaults, the round trip, validation (422),
projects the caller cannot see (404) and a project-limited API key (its
projects only, 403 for the global part).
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member, MemberRole
from specivo.models.notification import NotificationPreference
from specivo.models.project import Project, ProjectKeyAlias
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.project import ProjectFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

API = "/api/v1/notification-preferences/"

DEFAULTS = {
    "direct": {"in_app": True, "email": True},
    "comments": {"in_app": True, "email": True},
    "changes": {"in_app": True, "email": False},
    "system": {"in_app": True, "email": True},
}


@dataclass
class World:
    a: Project
    b: Project
    hidden: Project


async def _member(db: AsyncSession, user: User, project: Project) -> None:
    role = Role(name=f"NPA-{project.key}-{user.id}", permissions=["view_issues"], builtin=0, issues_visibility="all")
    db.add(role)
    await db.flush()
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> World:
    a = ProjectFactory.build(key="NPAA", identifier="npaa", name="Prefs API A", is_public=False)
    b = ProjectFactory.build(key="NPAB", identifier="npab", name="Prefs API B", is_public=False)
    hidden = ProjectFactory.build(key="NPAH", identifier="npah", name="Prefs API Hidden", is_public=False)
    db_session.add_all([a, b, hidden])
    await db_session.commit()
    return World(a, b, hidden)


@pytest_asyncio.fixture
async def member(auth_client: AsyncClient, db_session: AsyncSession, world: World) -> User:
    user = auth_client.state.user
    await _member(db_session, user, world.a)
    await _member(db_session, user, world.b)
    await db_session.commit()
    clear_role_cache(db_session)
    return user


async def test_get_answers_the_defaults(auth_client: AsyncClient) -> None:
    resp = await auth_client.get(API)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "categories": DEFAULTS,
        "projects": {},
        "agent_activity": "all",
        "email_delay_minutes": 10,
        "live_announcements": True,
    }


async def test_put_round_trips_and_answers_the_new_document(
    auth_client: AsyncClient, db_session: AsyncSession, member: User, world: World
) -> None:
    body = {
        "categories": {**DEFAULTS, "changes": {"in_app": False, "email": True}},
        "projects": {"npaa": {"changes": {"in_app": True, "email": False}}},
        "agent_activity": "important",
        "email_delay_minutes": 25,
        "live_announcements": False,
    }
    resp = await auth_client.put(API, json=body)

    assert resp.status_code == 200, resp.text
    expected = {**body, "projects": {"NPAA": {"changes": {"in_app": True, "email": False}}}}
    assert resp.json() == expected
    assert (await auth_client.get(API)).json() == expected

    # Only what differs from the defaults is stored globally.
    rows = await db_session.execute(
        select(NotificationPreference.project_id, NotificationPreference.category).where(
            NotificationPreference.user_id == member.id
        )
    )
    assert set(rows) == {(None, "changes"), (world.a.id, "changes")}

    resp = await auth_client.put(API, json={"projects": {"NPAA": None}})
    assert resp.json()["projects"] == {}
    assert resp.json()["categories"]["changes"] == {"in_app": False, "email": True}


@pytest.mark.parametrize(
    "body",
    [
        {"categories": {"assignment": {"in_app": True, "email": True}}},
        {"categories": {"comments": {"in_app": True, "email": True, "push": True}}},
        {"categories": {"comments": {"in_app": True}}},
        {"categories": {"comments": {"in_app": "yes", "email": True}}},
        {"categories": {"direct": {"in_app": False, "email": True}}},
        {"projects": {"NPAA": {"direct": {"in_app": False, "email": False}}}},
        {"projects": {"NPAA": {"bogus": {"in_app": True, "email": True}}}},
        {"email_delay_minutes": 61},
        {"email_delay_minutes": -1},
        {"email_delay_minutes": "5"},
        {"agent_activity": "some"},
        {"live_announcements": "no"},
        {"unknown": 1},
    ],
)
async def test_invalid_bodies_are_422(auth_client: AsyncClient, member: User, body: dict) -> None:
    resp = await auth_client.put(API, json=body)

    assert resp.status_code == 422, resp.text


async def test_a_project_the_caller_cannot_see_is_404(auth_client: AsyncClient, member: User) -> None:
    for key in ("NPAH", "NOSUCH"):
        resp = await auth_client.put(
            API,
            json={
                "categories": {"comments": {"in_app": False, "email": False}},
                "projects": {key: {"changes": {"in_app": False, "email": False}}},
            },
        )
        assert resp.status_code == 404, resp.text
    # Nothing was written: the global part is still the default.
    assert (await auth_client.get(API)).json()["categories"] == DEFAULTS


async def test_a_project_limited_key_touches_only_its_projects(
    agent_client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    agent = agent_client.state.user
    await _member(db_session, agent, world.a)
    await _member(db_session, agent, world.b)
    db_session.add(
        NotificationPreference(user_id=agent.id, project_id=world.b.id, category="changes", in_app=False, email=False)
    )
    _key, limited = await ApiKeyService().create_key(
        db_session, user_id=agent.id, name="npa-limited", scopes={"projects": [world.a.key]}, check_scope_access=False
    )
    await db_session.commit()
    clear_role_cache(db_session)

    agent_client.headers["Authorization"] = f"Bearer {limited}"
    resp = await agent_client.get(API)
    assert resp.status_code == 200, resp.text
    assert resp.json()["projects"] == {}  # NPAB is outside the key

    assert (await agent_client.put(API, json={"categories": DEFAULTS})).status_code == 403
    assert (await agent_client.put(API, json={"email_delay_minutes": 5})).status_code == 403
    assert (await agent_client.put(API, json={"projects": {"NPAB": {}}})).status_code == 404
    # Removing a project outside the key is skipped: NPAB's row stays.
    assert (await agent_client.put(API, json={"projects": {"NPAB": None}})).status_code == 200
    resp = await agent_client.put(API, json={"projects": {"NPAA": {"comments": {"in_app": False, "email": True}}}})
    assert resp.status_code == 200, resp.text
    assert resp.json()["projects"] == {"NPAA": {"comments": {"in_app": False, "email": True}}}

    agent_client.headers["Authorization"] = f"Bearer {agent_client.state.raw_key}"
    assert set((await agent_client.get(API)).json()["projects"]) == {"NPAA", "NPAB"}


async def test_a_null_entry_removes_the_rows_of_a_project_the_caller_lost(
    auth_client: AsyncClient, db_session: AsyncSession, member: User, world: World
) -> None:
    db_session.add(
        NotificationPreference(user_id=member.id, project_id=world.hidden.id, category="changes", in_app=False)
    )
    await db_session.commit()

    resp = await auth_client.put(API, json={"projects": {"NPAH": None, "GONE": None}, "agent_activity": "none"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["agent_activity"] == "none"
    left = await db_session.scalar(select(NotificationPreference.id).where(NotificationPreference.user_id == member.id))
    assert left is None


@pytest.mark.parametrize("keys", [("NPAH", "NPAHOLD"), ("NOPEA", "NOPEB")], ids=["hidden", "missing"])
async def test_null_entries_cannot_probe_hidden_projects(
    auth_client: AsyncClient, db_session: AsyncSession, member: User, world: World, keys: tuple[str, str]
) -> None:
    db_session.add(ProjectKeyAlias(project_id=world.hidden.id, old_key="NPAHOLD", renamed_by_id=member.id))
    await db_session.commit()
    before = (await auth_client.get(API)).json()

    resp = await auth_client.put(API, json={"projects": dict.fromkeys(keys)})

    assert resp.status_code == 200, resp.text
    assert resp.json() == before


async def test_old_and_new_key_of_a_lost_project_remove_its_rows_without_a_422(
    auth_client: AsyncClient, db_session: AsyncSession, member: User, world: World
) -> None:
    db_session.add_all(
        [
            ProjectKeyAlias(project_id=world.hidden.id, old_key="NPAHOLD", renamed_by_id=member.id),
            NotificationPreference(user_id=member.id, project_id=world.hidden.id, category="changes", in_app=False),
        ]
    )
    await db_session.commit()

    resp = await auth_client.put(API, json={"projects": {"NPAHOLD": None, "NPAH": None}})

    assert resp.status_code == 200, resp.text
    left = await db_session.scalar(select(NotificationPreference.id).where(NotificationPreference.user_id == member.id))
    assert left is None


async def test_two_keys_for_one_project_are_422(auth_client: AsyncClient, member: User) -> None:
    off = {"changes": {"in_app": False, "email": False}}
    resp = await auth_client.put(API, json={"projects": {"NPAA": off, "npaa": None}})

    assert resp.status_code == 422, resp.text
    assert "NPAA" in resp.text and "npaa" in resp.text


async def test_the_old_patch_route_is_gone(auth_client: AsyncClient) -> None:
    resp = await auth_client.patch(API, json={"category": "direct", "in_app": True, "email": False})
    assert resp.status_code == 405


async def test_the_preferences_page_renders_the_card(auth_client: AsyncClient, member: User, world: World) -> None:
    await auth_client.put(API, json={"projects": {"NPAB": {"changes": {"in_app": False, "email": False}}}})

    resp = await auth_client.get("/my/preferences/", cookies={"access_token": auth_client.state.token})

    assert resp.status_code == 200, resp.text
    assert 'id="notifications"' in resp.text
    assert "notificationPreferences(" in resp.text
    assert "Prefs API B" in resp.text  # the project's name, for the override list
    assert "available in a future release" not in resp.text
