"""Core's answers to the conversations ports: people as a reader may see them, and who may reach which projects.

Privacy: the ``People`` port names a user only for a reader who may list
them; two non-admin readers who may list different users each get the other
one as "Someone", and the hidden name is in neither answer.

On behalf of: ``ProjectAccess.grants`` for a person's own key,
for a service account acting for a person who may open the project and for
one who may not, for an autonomous run, and within a project-limited key.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import ports
from specivo.conversations.api import KIND_MEETING
from specivo.models.project import EnabledModule, Project
from specivo.models.role import USERS_VISIBILITY_MEMBERS, Role
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.acting_principal import ActingPrincipal
from specivo.services.api_key_scope import ProjectScope, bound_scope
from specivo.services.permission_service import clear_role_cache
from tests.factories.project import ProjectFactory
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.meeting_world import join

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


class _Setup:
    def __init__(self, north: Project, south: Project, users: dict[str, User]) -> None:
        self.north, self.south, self.users = north, south, users


@pytest.fixture
async def setup(db_session: AsyncSession) -> _Setup:
    north = ProjectFactory.build(key="PNO", identifier="pno")
    south = ProjectFactory.build(key="PSO", identifier="pso")
    users = {
        name: UserFactory.build(login=f"ports_{name}", display_name=f"Ports {name.title()}", status="active")
        for name in ("reader_north", "reader_south", "colleague_north", "colleague_south", "outsider")
    }
    users["agent"] = ServiceAccountFactory.build(login="ports_agent", status="active")
    db_session.add_all([north, south, *users.values()])
    await db_session.flush()
    db_session.add_all([EnabledModule(project_id=p.id, name="meetings") for p in (north, south)])
    role = Role(
        name="Ports viewer",
        permissions=["view_issues", "view_meetings"],
        builtin=0,
        issues_visibility="default",
        users_visibility=USERS_VISIBILITY_MEMBERS,
    )
    db_session.add(role)
    await db_session.flush()
    for name in ("reader_north", "colleague_north", "agent"):
        await join(db_session, users[name], north, role)
    for name in ("reader_south", "colleague_south"):
        await join(db_session, users[name], south, role)
    await db_session.commit()
    clear_role_cache(db_session)
    return _Setup(north, south, users)


async def test_people_are_named_only_for_readers_who_may_list_them(db_session: AsyncSession, setup: _Setup) -> None:
    people = ports.people()
    ids = {setup.users["colleague_north"].id, setup.users["colleague_south"].id}
    north_view = await people.people_out(db_session, setup.users["reader_north"], ids)
    south_view = await people.people_out(db_session, setup.users["reader_south"], ids)

    assert north_view[setup.users["colleague_north"].id].name == "Ports Colleague_North"
    assert south_view[setup.users["colleague_south"].id].name == "Ports Colleague_South"
    hidden_from_north = north_view[setup.users["colleague_south"].id]
    hidden_from_south = south_view[setup.users["colleague_north"].id]
    assert (hidden_from_north.id, hidden_from_north.login) == (None, None)
    assert (hidden_from_south.id, hidden_from_south.login) == (None, None)
    north_body = "".join(p.model_dump_json() for p in north_view.values())
    south_body = "".join(p.model_dump_json() for p in south_view.values())
    assert "Colleague_South" not in north_body and "ports_colleague_south" not in north_body
    assert "Colleague_North" not in south_body and "ports_colleague_north" not in south_body


async def test_listable_users_and_existence(db_session: AsyncSession, setup: _Setup) -> None:
    people = ports.people()
    ids = {u.id for u in setup.users.values()}
    listable = await people.listable_user_ids(db_session, [setup.users["reader_north"]], ids)
    # Members of the reader's project, real and active; no service account, nobody from the other project.
    assert listable == {setup.users[n].id for n in ("reader_north", "colleague_north")}
    both = await people.listable_user_ids(db_session, [setup.users["reader_north"], setup.users["reader_south"]], ids)
    assert both == set()
    assert await people.existing_ids(db_session, "user", [*ids, 2_000_000_000]) == ids
    assert await people.existing_ids(db_session, "api_key", [2_000_000_000]) == set()


async def _granted(session: AsyncSession, actor: User, kind: str) -> set[int]:
    """The projects every grant opens: the actor's, narrowed by the person's an agent acts for."""
    grants = await ports.access().grants(session, actor, kind)
    assert grants and grants[0].user_id == actor.id
    return set(frozenset.intersection(*(grant.project_ids for grant in grants)))


async def test_granted_projects_on_behalf_of(db_session: AsyncSession, setup: _Setup) -> None:
    access = ports.access()
    agent, north, south = setup.users["agent"], setup.north.id, setup.south.id

    # A person's own key: their own projects.
    reader = setup.users["reader_north"]
    with acting_principal.bound(ActingPrincipal(actor_id=reader.id, api_key_id=1, on_behalf_of_id=reader.id)):
        assert await _granted(db_session, reader, KIND_MEETING) == {north}
        principal = access.principal(reader)
    assert principal is not None and principal.api_key_id == 1 and principal.on_behalf_of_id == reader.id

    # A service account for a person who may open the project too.
    with acting_principal.bound(
        ActingPrincipal(actor_id=agent.id, api_key_id=2, on_behalf_of_id=setup.users["colleague_north"].id)
    ):
        assert await _granted(db_session, agent, KIND_MEETING) == {north}
    # ... and for a person who may not: nothing, though the agent may.
    with acting_principal.bound(
        ActingPrincipal(actor_id=agent.id, api_key_id=2, on_behalf_of_id=setup.users["outsider"].id)
    ):
        assert await _granted(db_session, agent, KIND_MEETING) == set()
    # Autonomous: the agent's own reach.
    with acting_principal.autonomous():
        assert await _granted(db_session, agent, KIND_MEETING) == {north}
        assert access.in_browser(agent) is False

    # A project-limited key narrows any answer.
    with bound_scope(ProjectScope(project_ids=frozenset({south}))):
        assert await _granted(db_session, reader, KIND_MEETING) == set()
    assert await access.module_enabled(db_session, north, KIND_MEETING) is True


async def test_project_facts_leave_out_gone_projects(db_session: AsyncSession, setup: _Setup) -> None:
    facts = await ports.facts().facts(db_session, [setup.north.id, 2_000_000_000])
    assert set(facts) == {setup.north.id}
    assert facts[setup.north.id].key == "PNO"
