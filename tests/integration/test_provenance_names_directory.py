"""Provenance names follow the user directory on every read (REST links, decisions, decision pages, history).

A user only in the hidden project (``stranger``) records a decision, adds a
link, accepts a model's link, decided a decision, is the person an agent acted
for and is the assignee of issue ``open``. ``reader`` has a restricted
directory (``members_of_visible_projects``), so the stranger's login must
reach it nowhere: each name is "a person", and the stranger is no node of the
graph. ``recorder`` (unrestricted) and ``admin`` still see the login. An agent
acting for a person with a restricted directory is held to that person's
directory too, while the agent for nobody with the same roles is not.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.utils import utcnow
from specivo.models.decision import Decision, DecisionDecider
from specivo.models.entity_link import EntityLink
from specivo.models.member import Member, MemberRole
from specivo.models.provenance import ORIGIN_AGENT, ORIGIN_LLM, ORIGIN_PERSON
from specivo.models.role import USERS_VISIBILITY_MEMBERS, Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from specivo.services.decision_detail import history
from specivo.services.link_provenance import HIDDEN_PERSON
from specivo.services.permission_service import clear_role_cache
from specivo.services.security_audit_service import AuditEvent
from tests.factories.decision import add_decision
from tests.factories.user import UserFactory
from tests.integration.decision_world import World, build_world, call
from tests.integration.meeting_world import join

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

STRANGER = "pvn_stranger"
STRANGER_NAME = "PVN Stranger"


@dataclass
class Setup:
    world: World
    stranger: User
    by_person: Decision
    for_person: Decision


async def _restrict_reader(db: AsyncSession, prefix: str) -> None:
    """``reader`` lists members only, and reads the wiki too (a link starts on a page)."""
    role = await db.scalar(select(Role).where(Role.name == f"{prefix} Reader"))
    assert role is not None
    role.users_visibility = USERS_VISIBILITY_MEMBERS
    role.permissions = [*role.permissions, "view_wiki"]


async def _links(db: AsyncSession, world: World, stranger: User) -> None:
    """The stranger's own link (issue ``open`` to the page) and a model's link they started and accepted (back)."""
    page = world.page
    assert page is not None
    db.add(
        EntityLink(
            source_type="issue",
            source_issue_id=world.issues["open"].id,
            source_project_id=world.project.id,
            kind="typed_link",
            target_type="wiki_page",
            target_wiki_page_id=page.id,
            target_project_id=world.project.id,
            target_ref=page.slug,
            link_type="documents",
            origin=ORIGIN_PERSON,
            created_by_id=stranger.id,
        )
    )
    db.add(
        EntityLink(
            source_type="wiki_page",
            source_wiki_page_id=page.id,
            source_project_id=world.project.id,
            kind="typed_link",
            target_type="issue",
            target_issue_id=world.issues["open"].id,
            target_project_id=world.project.id,
            target_ref=world.ref("open"),
            link_type="decided_in",
            origin=ORIGIN_LLM,
            origin_detail="mock-model",
            created_on_behalf_of_id=stranger.id,
            confirmed_by_id=stranger.id,
            confirmed_at=utcnow(),
        )
    )


@pytest.fixture
async def setup(db_session: AsyncSession) -> Setup:
    return await build_setup(db_session, "PVN")


async def build_setup(db_session: AsyncSession, prefix: str) -> Setup:
    """The decision world of *prefix* with the stranger's decisions, links, audit row and assignment."""
    world = await build_world(db_session, prefix)
    stranger = UserFactory.build(login=f"{prefix.lower()}_stranger", display_name=f"{prefix} Stranger", status="active")
    db_session.add(stranger)
    await db_session.flush()
    manager_role = await db_session.scalar(select(Role).where(Role.name == f"{prefix} Manager"))
    assert manager_role is not None
    await join(db_session, stranger, world.hidden, manager_role)
    await _restrict_reader(db_session, prefix)
    by_person = await add_decision(
        db_session, project=world.project, author=stranger, origin=ORIGIN_PERSON, created_by_id=stranger.id
    )
    db_session.add(DecisionDecider(decision_id=by_person.id, user_id=stranger.id, position=0))
    db_session.add(
        SecurityAuditLog(
            event_type=str(AuditEvent.DECISION_CREATED),
            user_id=stranger.id,
            resource_type="decision",
            resource_id=by_person.id,
            project_id=world.project.id,
            details={},
        )
    )
    loner = world.user("loner")
    for_person = await add_decision(
        db_session,
        project=world.project,
        author=loner,
        origin=ORIGIN_AGENT,
        created_by_id=loner.id,
        created_on_behalf_of_id=stranger.id,
    )
    await _links(db_session, world, stranger)
    world.issues["open"].assigned_to_id = stranger.id
    await db_session.commit()
    clear_role_cache(db_session)
    return Setup(world, stranger, by_person, for_person)


async def restrict_recorder(db_session: AsyncSession, w: World) -> None:
    """``recorder`` (the person ``agent_for_recorder`` works for) lists members only from now on."""
    restricted = Role(
        name=f"{w.prefix} Recorder restricted",
        permissions=["view_issues", "view_wiki", "manage_decisions"],
        builtin=0,
        issues_visibility="default",
        users_visibility=USERS_VISIBILITY_MEMBERS,
    )
    db_session.add(restricted)
    await db_session.flush()
    member_id = await db_session.scalar(
        select(Member.id).where(Member.user_id == w.user("recorder").id, Member.project_id == w.project.id)
    )
    role_row = await db_session.scalar(select(MemberRole).where(MemberRole.member_id == member_id))
    assert role_row is not None
    role_row.role_id = restricted.id
    await db_session.commit()
    clear_role_cache(db_session)


def _url(world: World, number: int) -> str:
    return f"{world.base}{number}/"


def _links_url(world: World) -> str:
    return f"/api/v1/issues/{world.ref('open')}/links/?kinds=assigned_to,typed_link"


def _hides(text: str) -> None:
    assert STRANGER not in text
    assert STRANGER_NAME not in text


async def _assert_hidden_for(client: AsyncClient, setup: Setup, who: str) -> None:
    """*who* reads every REST surface and is told "a person" each time, never the stranger's login."""
    w = setup.world
    person = await call(client, w, who, "GET", _url(w, setup.by_person.number))
    assert person.status_code == 200, person.text
    _hides(person.text)
    assert person.json()["recorded_by"] == HIDDEN_PERSON
    assert person.json()["recorded"] == "a person"
    assert person.json()["deciders"] == [{"login": None, "display_name": None, "name": None, "hidden": True}]
    agent = await call(client, w, who, "GET", _url(w, setup.for_person.number))
    _hides(agent.text)
    assert agent.json()["recorded_by"] == f"{w.prefix.lower()}_loner"
    assert agent.json()["on_behalf_of"] == HIDDEN_PERSON
    assert agent.json()["recorded"] == f"{w.prefix.lower()}_loner on behalf of a person"
    _hides((await call(client, w, who, "GET", w.base)).text)
    # The decider filter answers a hidden login like an unknown one.
    assert (await call(client, w, who, "GET", w.base, params={"decider": STRANGER})).json()["total_count"] == 0
    links = await call(client, w, who, "GET", _links_url(w))
    assert links.status_code == 200, links.text
    _hides(links.text)
    shapes = {e["provenance"]["origin"]: e["provenance"] for e in links.json()["edges"] if e.get("provenance")}
    assert shapes[ORIGIN_PERSON]["by"] == HIDDEN_PERSON
    assert shapes[ORIGIN_LLM]["on_behalf_of"] == HIDDEN_PERSON
    assert shapes[ORIGIN_LLM]["confirmed_by"] == HIDDEN_PERSON


async def test_a_restricted_reader_is_told_a_person(client: AsyncClient, setup: Setup) -> None:
    await _assert_hidden_for(client, setup, "reader")


@pytest.mark.parametrize("who", ["manager", "admin", "loner"])
async def test_an_unrestricted_reader_sees_the_names(
    client: AsyncClient, setup: Setup, db_session: AsyncSession, who: str
) -> None:
    """An unrestricted member, an admin, and an agent for nobody with the roles of the (restricted) recorder."""
    await restrict_recorder(db_session, setup.world)
    w = setup.world
    person = (await call(client, w, who, "GET", _url(w, setup.by_person.number))).json()
    assert person["recorded_by"] == STRANGER
    assert person["deciders"][0]["login"] == STRANGER
    agent = (await call(client, w, who, "GET", _url(w, setup.for_person.number))).json()
    assert agent["on_behalf_of"] == STRANGER
    assert agent["recorded"] == f"pvn_loner on behalf of {STRANGER}"
    assert (await call(client, w, who, "GET", w.base, params={"decider": STRANGER})).json()["total_count"] == 1
    links = await call(client, w, who, "GET", _links_url(w))
    assert f"user:{STRANGER}" in links.text
    shapes = {e["provenance"]["origin"]: e["provenance"] for e in links.json()["edges"] if e.get("provenance")}
    assert shapes[ORIGIN_PERSON]["by"] == STRANGER


async def test_an_agent_is_held_to_its_persons_directory(
    client: AsyncClient, setup: Setup, db_session: AsyncSession
) -> None:
    """The agent's own roles see every user; the person it works for may not see the stranger."""
    await restrict_recorder(db_session, setup.world)
    await _assert_hidden_for(client, setup, "agent_for_recorder")


async def test_pages_say_a_person(client: AsyncClient, setup: Setup) -> None:
    w = setup.world
    jar = {"access_token": _make_access_token(w.user("reader"), get_settings())}
    html = (await client.get(f"/projects/{w.prefix}/decisions/{setup.by_person.number}/", cookies=jar)).text
    _hides(html)
    assert "Recorded by a person<" in html
    html = (await client.get(f"/projects/{w.prefix}/decisions/{setup.for_person.number}/", cookies=jar)).text
    _hides(html)
    assert "Recorded by pvn_loner on behalf of a person<" in html
    block = await client.get(f"/partials/issues/{w.ref('open')}/mentions/", cookies=jar)
    assert block.status_code == 200, block.text
    _hides(block.text)
    assert "added by a person" in block.text


async def test_the_decision_history_follows_the_directory(setup: Setup, db_session: AsyncSession) -> None:
    w, decision = setup.world, setup.by_person
    assert [row.who for row in await history(db_session, w.user("reader"), decision)] == ["a person"]
    assert [row.who for row in await history(db_session, w.user("recorder"), decision)] == [STRANGER]
    anonymous = User(id=0, login="anonymous", is_anonymous=True)
    assert [row.who for row in await history(db_session, anonymous, decision)] == ["someone"]
