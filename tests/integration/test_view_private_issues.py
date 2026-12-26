"""The ``view_private_issues`` permission: members of a role holding it see private issues they do not own.

The world: a private project holds a public issue and a private one that
Olive wrote (unassigned, so it is nobody else's own). Its readers:

- ``holder``: a role with ``view_issues`` and ``view_private_issues``, visibility ``default``;
- ``plain``: ``view_issues`` only;
- ``own_holder``: both permissions, visibility ``own``: the permission adds nothing;
- ``group_holder``: the holder role, held through a user group;
- ``mixed``: a direct ``view_issues`` membership plus the group's holder membership;
- ``full``: a role with Full access (``*``), which holds every permission;
- ``split``: a ``view_issues`` role plus a role with ``view_private_issues`` but no
  ``view_issues``: the permission counts only on a role that grants ``view_issues``;
- ``agent_for_plain`` / ``agent_for_holder``: service accounts with the holder role,
  working for ``plain`` and for ``holder``. An agent sees no more than its person.

Every central reader is checked: the cross-project and per-project clauses,
the Python check, notification recipients, the search SQL (for agents too),
recurring patterns, live updates, and the REST and web issue list and issue
page (the MCP tools in ``test_mcp_view_private_issues``). On a public project
neither a signed-in non-member nor an anonymous visitor reaches the
permission, even when the Non member row holds it. The issue list's statement
count is pinned, and is the same with and without the permission.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role, RoleBuiltin
from specivo.models.user import User
from specivo.models.user_group import UserGroup, UserGroupMember
from specivo.realtime.events import Audience
from specivo.realtime.topics import Grant, TopicRef, audience_allows, authorise
from specivo.services import acting_principal, pattern_visibility
from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions
from specivo.services.anonymous_user_service import get_anonymous_user
from specivo.services.api_key_service import ApiKeyService
from specivo.services.issue_service import IssueService
from specivo.services.permission_service import Permission, clear_role_cache
from specivo.services.search_service import SearchService
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.recurring_pattern import RecurringPatternFactory
from tests.factories.user import TEST_PASSWORD, AdminUserFactory, ServiceAccountFactory, UserFactory

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.usefixtures("pinned_lookup_cache"),
]

_svc = IssueService()
# The web issue list of a member, after a warm-up request; the permission adds a condition, not a query.
ISSUE_LIST_STATEMENTS = 14
_PRIVATE = ["view_issues", "view_private_issues"]
_SEES = ("holder", "group_holder", "mixed", "full", "agent_for_holder")
_BLIND = ("plain", "own_holder", "split", "agent_for_plain")


@dataclass
class World:
    project: Project
    other: Project
    olive: User
    pub: Issue
    priv: Issue
    users: dict[str, User] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)


async def _role(db: AsyncSession, name: str, permissions: list[str], visibility: str = "default") -> Role:
    role = Role(name=f"VPI {name}", permissions=permissions, builtin=0, issues_visibility=visibility)
    db.add(role)
    await db.flush()
    return role


async def _join(db: AsyncSession, project: Project, roles: list[Role], *, user=None, group=None) -> None:
    member = Member(project_id=project.id, user_id=user.id if user else None, group_id=group.id if group else None)
    db.add(member)
    await db.flush()
    db.add_all(MemberRole(member_id=member.id, role_id=role.id) for role in roles)
    await db.flush()


async def _project(db: AsyncSession, key: str) -> Project:
    project = ProjectFactory.build(key=key, identifier=key.lower(), name=f"Project {key}", is_public=False)
    db.add(project)
    await db.flush()
    db.add(EnabledModule(project_id=project.id, name="issue_tracking"))
    await db.flush()
    return project


async def _issue(db: AsyncSession, project: Project, author: User, seq: int, subject: str, private: bool) -> Issue:
    status = StatusFactory.build(name=f"VPI New {seq}", position=seq, category="backlog")
    db.add(status)
    await db.flush()
    tracker = TrackerFactory.build(name=f"VPI Task {seq}", default_status_id=status.id)
    priority = PriorityFactory.build(name=f"VPI Normal {seq}", position=seq)
    db.add_all([tracker, priority])
    await db.flush()
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=seq,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=author.id,
        assigned_to_id=None,
        subject=subject,
        is_private=private,
    )
    db.add(issue)
    project.issue_sequence = seq
    await db.flush()
    return issue


async def _person(db: AsyncSession, w: World, name: str, **kwargs) -> User:
    factory = ServiceAccountFactory if name.startswith("agent") else UserFactory
    user = factory.build(login=f"vpi_{name}", status="active", **kwargs)
    db.add(user)
    await db.flush()
    w.users[name] = user
    return user


async def build_world(db: AsyncSession) -> World:
    """Build the module docstring's world."""
    project = await _project(db, "VPIP")
    other = await _project(db, "VPIO")
    olive = UserFactory.build(login="vpi_olive", status="active")
    db.add(olive)
    await db.flush()
    pub = await _issue(db, project, olive, 1, "Open harbour plan", private=False)
    priv = await _issue(db, project, olive, 2, "Quiet harbour plan", private=True)
    w = World(project=project, other=other, olive=olive, pub=pub, priv=priv)

    holder_role = await _role(db, "Holder", _PRIVATE)
    plain_role = await _role(db, "Plain", ["view_issues"])
    own_role = await _role(db, "Own holder", _PRIVATE, visibility="own")
    lone_private = await _role(db, "Private without view", ["view_private_issues"])
    await _join(db, project, [plain_role], user=olive)

    full_role = await _role(db, "Full access", ["*"])
    for name, roles in (
        ("holder", [holder_role]),
        ("full", [full_role]),
        ("mixed", [plain_role]),
        ("plain", [plain_role]),
        ("own_holder", [own_role]),
        ("split", [plain_role, lone_private]),
    ):
        await _join(db, project, roles, user=await _person(db, w, name))
    await _join(db, other, [holder_role], user=w.users["holder"])

    group = UserGroup(name="VPI holders")
    db.add(group)
    await db.flush()
    group_holder = await _person(db, w, "group_holder")
    db.add(UserGroupMember(group_id=group.id, user_id=group_holder.id))
    db.add(UserGroupMember(group_id=group.id, user_id=w.users["mixed"].id))
    await _join(db, project, [holder_role], group=group)

    for name, person in (("agent_for_plain", "plain"), ("agent_for_holder", "holder")):
        agent = await _person(db, w, name, works_for_id=w.users[person].id)
        await _join(db, project, [holder_role], user=agent)
        _row, w.keys[name] = await ApiKeyService().create_key(db, agent.id, f"vpi-{name}", check_scope_access=False)
    limited, w.keys["holder_limited"] = await ApiKeyService().create_key(
        db, w.users["holder"].id, "vpi-holder-limited", check_scope_access=False
    )
    limited.scopes = {"projects": [other.key]}
    await db.commit()
    clear_role_cache(db)
    return w


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> World:
    clear_role_cache(db_session)
    yield await build_world(db_session)
    clear_role_cache(db_session)


async def _bearer(client: AsyncClient, w: World, name: str) -> dict[str, str]:
    if name in w.keys:
        return {"Authorization": f"Bearer {w.keys[name]}"}
    resp = await client.post("/api/v1/auth/login/", json={"login": f"vpi_{name}", "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _cookies(client: AsyncClient, name: str) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login/", json={"login": f"vpi_{name}", "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"access_token": resp.json()["access_token"]}


# ---------------------------------------------------------------------------
# Service level: the central functions
# ---------------------------------------------------------------------------


_PEOPLE_SEE = ("holder", "group_holder", "mixed", "full")
_PEOPLE_BLIND = ("plain", "own_holder", "split")


@pytest.mark.parametrize("name", _PEOPLE_SEE + _PEOPLE_BLIND)
async def test_central_rules_agree(db_session: AsyncSession, world: World, name: str) -> None:
    user = world.users[name]
    sees = name in _PEOPLE_SEE
    cross = await _svc.visible_issues_clause(db_session, user)
    per_project = await _svc.project_visible_issues_clause(db_session, user, world.project)
    for clause in (cross, per_project):
        ids = set(await db_session.scalars(select(Issue.id).where(Issue.project_id == world.project.id, clause)))
        assert (world.pub.id in ids) is (name != "own_holder")
        assert (world.priv.id in ids) is sees
    assert await _svc.is_visible(db_session, world.priv, user) is sees
    assert await _svc.is_visible(db_session, world.pub, user) is (name != "own_holder")


async def test_notification_recipients_follow_the_rule(db_session: AsyncSession, world: World) -> None:
    agents = ("agent_for_plain", "agent_for_holder")
    ids = [world.users[n].id for n in (*_PEOPLE_SEE, *_PEOPLE_BLIND, *agents)] + [world.olive.id]
    recipients = await _svc.users_who_can_view(db_session, world.priv, ids)
    # An agent hears only about what its person sees.
    assert {u.login for u in recipients} == {f"vpi_{n}" for n in (*_PEOPLE_SEE, "agent_for_holder", "olive")}
    # A role that shows only its holder's own issues shows nothing of Olive's.
    everyone = await _svc.users_who_can_view(db_session, world.pub, ids)
    assert {u.login for u in everyone} == {f"vpi_{n}" for n in (*_PEOPLE_SEE, "plain", "split", "olive", *agents)}


async def _search_ids(db: AsyncSession, user: User, project: Project) -> set[int]:
    """Issue ids of *project* the search visibility SQL admits for *user*."""
    search = SearchService()
    params = await search._visibility_params(db, user)
    sql = (
        f"{search._visibility_cte_sql(user)}\n"
        f"SELECT i.id FROM issues i WHERE i.project_id = :pid {search._issue_visibility_cte_clause(user)}"
    )
    return {row[0] for row in await db.execute(text(sql), {**params, "pid": project.id})}


async def test_search_sql_follows_the_rule(db_session: AsyncSession, world: World) -> None:
    for name in _PEOPLE_SEE + _PEOPLE_BLIND:
        ids = await _search_ids(db_session, world.users[name], world.project)
        assert (world.pub.id in ids) is (name != "own_holder"), name
        assert (world.priv.id in ids) is (name in _PEOPLE_SEE), name


@pytest.mark.parametrize(("name", "sees"), [("agent_for_holder", True), ("agent_for_plain", False)])
async def test_search_sql_binds_an_agent_to_its_person(
    db_session: AsyncSession, world: World, name: str, sees: bool
) -> None:
    agent = world.users[name]
    with acting_principal.as_account(agent):
        ids = await _search_ids(db_session, agent, world.project)
    assert world.pub.id in ids
    assert (world.priv.id in ids) is sees


@pytest.mark.parametrize(
    ("name", "sees"),
    [("holder", True), ("agent_for_holder", True), ("plain", False), ("agent_for_plain", False), ("own_holder", False)],
)
async def test_live_updates_follow_the_rule(db_session: AsyncSession, world: World, name: str, sees: bool) -> None:
    user = world.users[name]
    grant = await authorise(db_session, user.id, TopicRef("project", world.project.key))
    assert isinstance(grant, Grant)
    private = Audience(project_id=world.project.id, is_private=True, authored_by=(world.olive.id, None))
    assert audience_allows(grant, user.id, private) is sees
    public = Audience(project_id=world.project.id, authored_by=(world.olive.id, None))
    assert audience_allows(grant, user.id, public) is (name != "own_holder")
    note = Audience(
        project_id=world.project.id,
        private_note=True,
        note_author_id=world.olive.id,
        authored_by=(world.olive.id, None),
    )
    # A private note still needs view_private_notes, which none of these roles grant.
    assert audience_allows(grant, user.id, note) is False


async def test_archived_project_keeps_the_rule(db_session: AsyncSession, world: World) -> None:
    world.project.status = 9
    await db_session.commit()
    clear_role_cache(db_session)
    for name in ("holder", "plain"):
        clause = await _svc.visible_issues_clause(db_session, world.users[name])
        ids = set(await db_session.scalars(select(Issue.id).where(Issue.project_id == world.project.id, clause)))
        # An archived project stays readable to its members ...
        assert world.pub.id in ids, name
        # ... and only the holder sees the private issue there.
        assert (world.priv.id in ids) is (name == "holder"), name


async def test_public_project_non_members_never_reach_the_permission(db_session: AsyncSession, world: World) -> None:
    admin = AdminUserFactory.build(login="vpi_admin", status="active")
    outsider = UserFactory.build(login="vpi_outsider", status="active")
    db_session.add_all([admin, outsider])
    world.project.is_public = True
    await db_session.flush()
    non_member = await db_session.scalar(select(Role).where(Role.builtin == RoleBuiltin.NON_MEMBER))
    assert non_member is not None
    # Written past the role editor's ceiling: the rule ignores it on the Non member role anyway.
    non_member.permissions = ["view_issues", "view_private_issues"]
    await set_anonymous_permissions(db_session, world.project, [Permission.VIEW_ISSUES], admin)
    await set_anonymous_access_enabled(db_session, True, admin, confirmed_projects=[world.project.key])
    await db_session.commit()
    clear_role_cache(db_session)
    anonymous = await get_anonymous_user(db_session)
    assert anonymous is not None
    for reader in (outsider, anonymous):
        cross = await _svc.visible_issues_clause(db_session, reader)
        per_project = await _svc.project_visible_issues_clause(db_session, reader, world.project)
        for clause in (cross, per_project):
            ids = set(await db_session.scalars(select(Issue.id).where(Issue.project_id == world.project.id, clause)))
            assert ids == {world.pub.id}, reader.login
        assert await _svc.is_visible(db_session, world.priv, reader) is False
        assert await _search_ids(db_session, reader, world.project) == {world.pub.id}, reader.login
    recipients = await _svc.users_who_can_view(db_session, world.priv, [outsider.id])
    assert recipients == []


async def test_private_recurring_patterns_follow_the_rule(db_session: AsyncSession, world: World) -> None:
    pattern = RecurringPatternFactory.build(
        project_id=world.project.id,
        author_id=world.olive.id,
        template_tracker_id=world.priv.tracker_id,
        is_private=True,
        freq="daily",
        dtstart=datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
    )
    db_session.add(pattern)
    await db_session.commit()
    for name in _PEOPLE_SEE + _PEOPLE_BLIND:
        seen = await pattern_visibility.list_visible(db_session, world.users[name], world.project)
        assert (pattern.id in {p.id for p in seen}) is (name in _PEOPLE_SEE), name


# ---------------------------------------------------------------------------
# REST and web
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", _SEES + _BLIND)
async def test_rest_list_and_detail(client: AsyncClient, world: World, name: str) -> None:
    headers = await _bearer(client, world, name)
    listed = await client.get(f"/api/v1/projects/{world.project.key}/issues/?status=all", headers=headers)
    assert listed.status_code == 200, listed.text
    assert (world.pub.display_key in listed.text) is (name != "own_holder")
    sees = name in _SEES
    assert (world.priv.display_key in listed.text) is sees
    assert ("Quiet harbour" in listed.text) is sees
    detail = await client.get(f"/api/v1/issues/{world.priv.display_key}/", headers=headers)
    assert detail.status_code == (200 if sees else 404), detail.text


async def test_rest_key_limited_to_another_project_sees_nothing(client: AsyncClient, world: World) -> None:
    headers = await _bearer(client, world, "holder_limited")
    listed = await client.get(f"/api/v1/projects/{world.project.key}/issues/?status=all", headers=headers)
    # A project outside the key's limit does not exist for the key.
    assert listed.status_code == 404, listed.text
    assert world.priv.display_key not in listed.text
    detail = await client.get(f"/api/v1/issues/{world.priv.display_key}/", headers=headers)
    assert detail.status_code == 404


@pytest.mark.parametrize("name", ["holder", "plain", "own_holder"])
async def test_web_list_and_issue_page(client: AsyncClient, world: World, name: str) -> None:
    cookies = await _cookies(client, name)
    sees = name == "holder"
    page = await client.get(f"/projects/{world.project.key}/issues/?status=all", cookies=cookies)
    assert page.status_code == 200
    assert ("Quiet harbour" in page.text) is sees
    issue_page = await client.get(f"/issue/{world.priv.display_key}/", cookies=cookies)
    assert issue_page.status_code == (200 if sees else 404)


async def test_issue_list_statement_count_does_not_change(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    url = f"/projects/{world.project.key}/issues/?status=all"
    counts: dict[str, int] = {}
    for name in ("holder", "plain"):
        cookies = await _cookies(client, name)
        await client.get(url, cookies=cookies)
        with recorded_statements(db_session) as statements:
            resp = await client.get(url, cookies=cookies)
        assert resp.status_code == 200
        counts[name] = len(statements)
    assert counts["holder"] == counts["plain"] == ISSUE_LIST_STATEMENTS, counts


# ---------------------------------------------------------------------------
# Agents assigned a private issue: notifications and live updates follow the read rule
# ---------------------------------------------------------------------------


async def _assigned_agents(
    db: AsyncSession, w: World, person: str, sibling_role: str = "VPI Plain"
) -> tuple[Issue, User, User]:
    """Two agents of *person*; a private issue assigned to the first.

    The first has a role showing only public and own issues, the second
    (the sibling) *sibling_role*.
    """
    agents = []
    for n, name in ((1, "VPI Plain"), (2, sibling_role)):
        role = await db.scalar(select(Role).where(Role.name == name))
        assert role is not None
        agent = await _person(db, w, f"agent{n}_of_{person}", works_for_id=w.users[person].id)
        await _join(db, w.project, [role], user=agent)
        agents.append(agent)
    seq = 3  # after the two issues of the world
    issue = await _issue(db, w.project, w.olive, seq, f"Assigned harbour plan {person}", private=True)
    issue.assigned_to_id = agents[0].id
    await db.commit()
    clear_role_cache(db)
    return issue, agents[0], agents[1]


async def _reads(db: AsyncSession, issue: Issue, agent: User) -> tuple[bool, bool, bool]:
    """Whether *agent*, reading under its own principal, sees *issue*: Python check, clause, live update."""
    with acting_principal.as_account(agent):
        checked = await _svc.is_visible(db, issue, agent)
        clause = await _svc.visible_issues_clause(db, agent)
        listed = issue.id in set(await db.scalars(select(Issue.id).where(Issue.id == issue.id, clause)))
    grant = await authorise(db, agent.id, TopicRef("project", issue.project_key))
    assert isinstance(grant, Grant)
    # The audience lists the issue's assignee (one of the two agents), as the event producer does.
    assert issue.assigned_to_id is not None
    audience = Audience(
        project_id=issue.project_id,
        is_private=True,
        user_ids=(issue.assigned_to_id,),
        authored_by=(issue.author_id, None),
    )
    return checked, listed, audience_allows(grant, agent.id, audience)


@pytest.mark.parametrize(("person", "assignee_sees"), [("plain", False), ("holder", True)])
async def test_agent_assigned_a_private_issue_is_judged_like_its_reads(
    db_session: AsyncSession, world: World, person: str, assignee_sees: bool
) -> None:
    issue, assignee, sibling = await _assigned_agents(db_session, world, person)
    recipients = {u.id for u in await _svc.users_who_can_view(db_session, issue, [assignee.id, sibling.id])}
    pairs = await _svc.visible_pairs(db_session, [(issue, assignee.id), (issue, sibling.id)])

    # The assignee reads the issue only when its person may: plain may not, the holder may.
    assert await _reads(db_session, issue, assignee) == (assignee_sees,) * 3
    # Its sibling agent of the same person never gains from the other agent's assignment.
    assert await _reads(db_session, issue, sibling) == (False, False, False)
    assert recipients == ({assignee.id} if assignee_sees else set())
    assert pairs == ({(issue.id, assignee.id)} if assignee_sees else set())


async def test_a_sibling_agent_holding_the_permission_gains_nothing_from_its_persons_agent(
    db_session: AsyncSession, world: World
) -> None:
    """The person may not see others' private issues; the sibling may, and the issue is assigned to the first agent.

    The first agent's assignment is not its person's own, so the person does
    not see the issue and the sibling, bound to the person, does not either.
    Both agents are asked in one batch, as the notification writer does, so
    that what is found for the assignee cannot spill over to the sibling.
    """
    issue, assignee, sibling = await _assigned_agents(db_session, world, "plain", sibling_role="VPI Holder")
    recipients = {u.id for u in await _svc.users_who_can_view(db_session, issue, [assignee.id, sibling.id])}
    pairs = await _svc.visible_pairs(db_session, [(issue, assignee.id), (issue, sibling.id)])

    assert sibling.id not in recipients
    assert (issue.id, sibling.id) not in pairs
    assert await _reads(db_session, issue, sibling) == (False, False, False)
