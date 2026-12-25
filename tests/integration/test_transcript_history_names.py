"""Who changed a transcript, and who asked the speech service: names only for readers inside the project.

One rule (``meeting_participants.actors_out``) for the History tab, REST
``GET .../meetings/{n}/revisions/`` and "How was this transcript made": a
reader names the people only while every viewer (the reader, and the person
an agent acts for) is a member of the project (directly or through a group)
or an administrator whose rights reach it, and only users they may list.
Anyone else reads "a project member", or "an agent" for a service account,
without an id or login.

The speech service's host (``availability.service_host``) and a job's
``delivery_note`` go only to readers who manage meetings, in REST and MCP.

Readers on top of the meetings world (a public project whose Non member role
views meetings): ``grouped`` (a Viewer only through a group), ``admin_agent``
(an administrator service account working for ``outsider``),
``member_agent`` (an agent with a Viewer membership working for
``outsider``), ``loose_agent`` (an agent without membership working for
``member``), ``admin_limited`` (``admin`` with a key limited to the other project),
``admin_here`` (``admin`` with a key limited to this project) and
``agent_inactive`` (an agent whose person is locked).
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.register.meeting_speech import specivo_meeting_speech
from specivo.models.member import Member, MemberRole
from specivo.models.provenance import ORIGIN_AGENT
from specivo.models.role import NON_MEMBER_ROLE_NAME, Role, RoleBuiltin
from specivo.models.speech_job import SpeechJob
from specivo.models.user_group import UserGroup, UserGroupMember
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration import mcp_meeting_world
from tests.integration.browser_session import browser_headers
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.meeting_world import World, build_world, call, create_meeting
from tests.integration.speech_jobs_world import VTT, connect, meeting_of, settle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

HOST = "speech.example.test"
NOTE = "webhook_unavailable"
HTMX = {"HX-Request": "true"}
#: Readers who see the names: members (own row or group), administrators reaching the project, member agents.
NAMED = ("manager", "member", "grouped", "admin", "admin_here", "agent")
#: Readers of the public project who see roles only.
UNNAMED = ("outsider", "admin_agent", "member_agent", "loose_agent")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    world = await build_world(db_session, "THN")
    world.project.is_public = True
    role = await db_session.scalar(select(Role).where(Role.builtin == RoleBuiltin.NON_MEMBER))
    if role is None:
        role = Role(name=NON_MEMBER_ROLE_NAME, builtin=RoleBuiltin.NON_MEMBER, permissions=[])
        db_session.add(role)
    role.permissions = sorted({*(role.permissions or []), "view_issues", "view_meetings"})

    grouped = UserFactory.build(login="thn_grouped", display_name="THN grouped", status="active")
    gone = UserFactory.build(login="thn_gone", display_name="THN gone", status="active")
    db_session.add_all([grouped, gone])
    await db_session.flush()
    group = UserGroup(name="THN readers")
    db_session.add(group)
    await db_session.flush()
    db_session.add(UserGroupMember(group_id=group.id, user_id=grouped.id))
    viewer = await db_session.scalar(select(Role).where(Role.name == "THN Viewer"))
    assert viewer is not None
    member = Member(group_id=group.id, project_id=world.project.id)
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=viewer.id))

    admin_agent = ServiceAccountFactory.build(
        login="thn_admin_agent",
        display_name="THN admin agent",
        status="active",
        is_admin=True,
        works_for_id=world.user("outsider").id,
    )
    agent_inactive = ServiceAccountFactory.build(
        login="thn_agent_inactive", display_name="THN agent inactive", status="active", works_for_id=gone.id
    )
    member_agent = ServiceAccountFactory.build(
        login="thn_member_agent",
        display_name="THN member agent",
        status="active",
        works_for_id=world.user("outsider").id,
    )
    loose_agent = ServiceAccountFactory.build(
        login="thn_loose_agent", display_name="THN loose agent", status="active", works_for_id=world.user("member").id
    )
    db_session.add_all([admin_agent, agent_inactive, member_agent, loose_agent])
    await db_session.flush()
    own = Member(user_id=member_agent.id, project_id=world.project.id)
    db_session.add(own)
    await db_session.flush()
    db_session.add(MemberRole(member_id=own.id, role_id=viewer.id))
    world.users.update(
        grouped=grouped,
        gone=gone,
        admin_agent=admin_agent,
        agent_inactive=agent_inactive,
        member_agent=member_agent,
        loose_agent=loose_agent,
    )

    service = ApiKeyService()
    keys = {
        "grouped": (grouped.id, None),
        "admin_agent": (admin_agent.id, None),
        "agent_inactive": (agent_inactive.id, None),
        "member_agent": (member_agent.id, None),
        "loose_agent": (loose_agent.id, None),
        "admin_limited": (world.user("admin").id, {"projects": [world.other.id]}),
        "admin_here": (world.user("admin").id, {"projects": [world.project.id]}),
    }
    for name, (user_id, scopes) in keys.items():
        _key, raw = await service.create_key(
            db_session, user_id, f"thn-{name}", scopes=scopes, check_scope_access=False
        )
        world.keys[name] = raw
    await db_session.commit()
    clear_role_cache(db_session)
    return world


async def _agent_import(client: AsyncClient, db: AsyncSession, world: World) -> int:
    """A meeting whose transcript ``agent_for_author`` imported for ``author``: one revision naming both."""
    number = int((await create_meeting(client, world, title="Budget review"))["number"])
    files = {"file": ("call.vtt", VTT, "text/vtt")}
    resp = await call(client, world, "agent_for_author", "POST", f"{world.base}{number}/transcript/", files=files)
    assert resp.status_code == 201, resp.text
    await settle(db, world)
    return number


def _names(world: World) -> tuple[str, str]:
    return world.user("agent_for_author").display_name, world.user("author").display_name


async def _revisions(client: AsyncClient, world: World, who: str, number: int) -> dict:
    resp = await call(client, world, who, "GET", f"{world.base}{number}/revisions/")
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"], resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# REST revisions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", NAMED)
async def test_readers_inside_the_project_see_who_changed_the_transcript(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    number = await _agent_import(client, db_session, world)
    row = (await _revisions(client, world, who, number))["items"][0]
    agent, author = _names(world)
    assert (row["user"]["name"], row["on_behalf_of"]["name"]) == (agent, author)
    assert row["user"]["id"] == world.user("agent_for_author").id
    assert row["via_api_key"] is True and row["own_key"] is False


@pytest.mark.parametrize("who", UNNAMED)
async def test_readers_outside_the_project_see_roles_without_ids(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    number = await _agent_import(client, db_session, world)
    body = await _revisions(client, world, who, number)
    row = body["items"][0]
    assert row["user"] == {"id": None, "login": None, "name": "an agent"}
    assert row["on_behalf_of"] == {"id": None, "login": None, "name": "a project member"}
    agent, author = _names(world)
    for text in (agent, author, world.user("author").login, world.user("agent_for_author").login):
        assert text not in str(body)


async def test_an_admin_key_limited_to_another_project_cannot_open_the_history(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await _agent_import(client, db_session, world)
    resp = await call(client, world, "admin_limited", "GET", f"{world.base}{number}/revisions/")
    assert resp.status_code == 404, resp.text
    agent, author = _names(world)
    assert agent not in resp.text and author not in resp.text


async def test_an_admin_out_of_the_keys_projects_is_outside_the_project(db_session: AsyncSession, world: World) -> None:
    """The rule's own check (``admin_reaches``) when a limited key's scope leaves the project out."""
    from specivo.services import api_key_scope
    from specivo.services.nameable_users import names_members

    admin = world.user("admin")
    assert await names_members(db_session, world.project.id, admin) is True
    with api_key_scope.bound_scope(api_key_scope.ProjectScope(frozenset({world.other.id}))):
        assert await names_members(db_session, world.project.id, admin) is False
        assert await names_members(db_session, world.other.id, admin) is True


async def test_a_persons_own_key_reads_as_the_person(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = int((await create_meeting(client, world, title="Own key"))["number"])
    files = {"file": ("call.vtt", VTT, "text/vtt")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/transcript/", files=files)
    assert resp.status_code == 201, resp.text
    await settle(db_session, world)
    row = (await _revisions(client, world, "member", number))["items"][0]
    assert row["own_key"] is True and row["user"]["id"] == world.user("author").id
    assert await _history_who(client, world, "member", number) == world.user("author").display_name


async def test_an_agent_whose_person_is_inactive_reads_no_names(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await _agent_import(client, db_session, world)
    world.user("gone").status = "locked"
    await db_session.commit()
    resp = await call(client, world, "agent_inactive", "GET", f"{world.base}{number}/revisions/")
    assert resp.status_code in (401, 403), resp.text
    agent, author = _names(world)
    assert agent not in resp.text and author not in resp.text


# ---------------------------------------------------------------------------
# History tab
# ---------------------------------------------------------------------------


async def _history_who(client: AsyncClient, world: World, who: str, number: int) -> str:
    headers = await browser_headers(client, world.user(who).login)
    resp = await client.get(f"/projects/{world.project.key}/meetings/{number}/?tab=history", headers=headers)
    assert resp.status_code == 200, resp.text
    found = re.search(r'data-testid="history-who">(.*?)</span>\s*<span>', resp.text, re.DOTALL)
    assert found, resp.text
    return " ".join(re.sub(r"<[^>]+>", " ", found.group(1)).split())


@pytest.mark.parametrize("who", ["member", "grouped", "admin"])
async def test_the_history_tab_names_people_to_readers_inside_the_project(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    number = await _agent_import(client, db_session, world)
    agent, author = _names(world)
    assert await _history_who(client, world, who, number) == f"{agent} for {author}"


async def test_the_history_tab_shows_an_outsider_roles(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await _agent_import(client, db_session, world)
    headers = await browser_headers(client, world.user("outsider").login)
    page = await client.get(f"/projects/{world.project.key}/meetings/{number}/?tab=history", headers=headers)
    assert page.status_code == 200, page.text
    # The tab's list only: the meeting's "Created by" follows the general user-listing rule.
    listing = page.text[page.text.index('data-testid="meeting-history"') :]
    listing = listing[: listing.index("</ol>")]
    assert await _history_who(client, world, "outsider", number) == "an agent for a project member"
    for name in (*_names(world), world.user("author").login, world.user("agent_for_author").login):
        assert name not in listing


# ---------------------------------------------------------------------------
# Speech panel: the same rule for "How was this transcript made"
# ---------------------------------------------------------------------------


async def _made_by_agent(client: AsyncClient, db: AsyncSession, world: World) -> int:
    number = int((await create_meeting(client, world, title="Planning"))["number"])
    meeting = await meeting_of(db, world, number)
    now = datetime.now(UTC)
    db.add(
        SpeechJob(
            project_id=world.project.id,
            meeting_id=meeting.id,
            delivery="poll",
            delivery_note=NOTE,
            finished_at=now,
            kind="transcribe",
            status="succeeded",
            result="imported",
            imported_at=now,
            client_ref=uuid.uuid4().hex,
            origin=ORIGIN_AGENT,
            created_by_id=world.user("agent_for_author").id,
            created_on_behalf_of_id=world.user("author").id,
        )
    )
    await db.commit()
    await settle(db, world)
    return number


async def _requester(client: AsyncClient, world: World, who: str, number: int) -> str:
    headers = await browser_headers(client, world.user(who).login)
    resp = await client.get(f"/projects/{world.project.key}/meetings/{number}/speech/", headers={**headers, **HTMX})
    assert resp.status_code == 200, resp.text
    found = re.search(r'data-testid="speech-made-requester">(.*?)</dd>', resp.text, re.DOTALL)
    assert found, resp.text
    return " ".join(found.group(1).split())


async def test_the_panel_names_who_asked_to_a_member_through_a_group(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await _made_by_agent(client, db_session, world)
    agent, author = _names(world)
    assert await _requester(client, world, "grouped", number) == f"{agent}, for {author}"


async def test_the_panel_keeps_a_visible_users_name_someone(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    world.user("author").display_name = "Someone"
    await db_session.commit()
    number = await _made_by_agent(client, db_session, world)
    agent, _author = _names(world)
    assert await _requester(client, world, "member", number) == f"{agent}, for Someone"


async def test_the_panel_hides_a_user_the_member_may_not_list(
    client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The panel follows the listing rule too (``listable_by_viewers``), not the display name alone."""
    from specivo.services import meeting_participants

    number = await _made_by_agent(client, db_session, world)
    hidden = world.user("author").id
    listable = meeting_participants.listable_by_viewers

    async def without_author(session, reader, user_ids):  # type: ignore[no-untyped-def]
        return {uid: u for uid, u in (await listable(session, reader, user_ids)).items() if uid != hidden}

    monkeypatch.setattr(meeting_participants, "listable_by_viewers", without_author)
    agent, author = _names(world)
    shown = await _requester(client, world, "member", number)
    assert shown == f"{agent}, for someone" and author not in shown


# ---------------------------------------------------------------------------
# Service host and delivery note: meeting managers only
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("who", "manages"),
    [("manager", True), ("admin", True), ("agent_for_author", True), ("member", False), ("outsider", False)]
    + [("agent", False), ("grouped", False), ("admin_agent", False), ("member_agent", False)],
)
async def test_the_rest_status_gives_host_and_delivery_note_to_meeting_managers_only(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, manages: bool
) -> None:
    await connect(db_session)
    number = await _made_by_agent(client, db_session, world)
    resp = await call(client, world, who, "GET", f"{world.base}{number}/speech/")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["availability"]["service_host"] == (HOST if manages else None)
    assert body["jobs"][0]["delivery_note"] == (NOTE if manages else None)
    assert (HOST in resp.text) is manages
    one = await call(client, world, who, "GET", f"{world.base}{number}/speech/jobs/{body['jobs'][0]['id']}/")
    assert one.json()["delivery_note"] == (NOTE if manages else None)
    # Who asked, by id, only for readers inside the project.
    inside = who not in UNNAMED
    for job in (body["jobs"][0], one.json()):
        assert job["requested_by_id"] == (world.user("agent_for_author").id if inside else None)
        assert job["on_behalf_of_id"] == (world.user("author").id if inside else None)


@pytest.mark.parametrize(("who", "manages"), [("manager", True), ("member", False), ("outsider", False)])
async def test_the_panel_names_the_host_to_meeting_managers_only(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, manages: bool
) -> None:
    await connect(db_session)
    number = await _made_by_agent(client, db_session, world)
    headers = await browser_headers(client, world.user(who).login)
    resp = await client.get(f"/projects/{world.project.key}/meetings/{number}/speech/", headers={**headers, **HTMX})
    assert resp.status_code == 200, resp.text
    assert (HOST in resp.text) is (manages and 'data-testid="speech-confirm-host"' in resp.text)
    assert NOTE not in resp.text or manages


@pytest.mark.usefixtures("tool_engine", "use_test_session")
@pytest.mark.parametrize(("who", "manages"), [("agent_for_author", True), ("agent", False), ("member", False)])
async def test_the_mcp_status_gives_the_delivery_note_to_managers_only(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, manages: bool
) -> None:
    await connect(db_session)
    number = await _made_by_agent(client, db_session, world)
    status = await mcp_meeting_world.call(
        world, who, specivo_meeting_speech, ref=f"meeting:{world.project.key}/{number}", op="status"
    )
    assert "transcribe succeeded" in status
    assert (NOTE in status) is manages
    assert HOST not in status  # not restricted: the host is printed only for a restricted meeting


@pytest.mark.usefixtures("tool_engine", "use_test_session")
@pytest.mark.parametrize(("who", "manages"), [("author", True), ("member", False)])
async def test_the_mcp_status_names_the_host_of_a_restricted_meeting_to_managers_only(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, manages: bool
) -> None:
    await connect(db_session)
    participants = [{"user_id": world.user(name).id} for name in ("author", "member")]
    number = int(
        (await create_meeting(client, world, title="Restricted", visibility="participants", participants=participants))[
            "number"
        ]
    )
    await settle(db_session, world)
    status = await mcp_meeting_world.call(
        world, who, specivo_meeting_speech, ref=f"meeting:{world.project.key}/{number}", op="status"
    )
    assert "Restricted meeting: a person must send it from the browser" in status
    assert (HOST in status) is manages


# ---------------------------------------------------------------------------
# The same actors through other routes: who verified, who redacted
# ---------------------------------------------------------------------------


async def _verified_and_redacted(client: AsyncClient, db: AsyncSession, world: World) -> int:
    """The agent's import, then ``author`` (signed in) redacts passage 1 and verifies the transcript."""
    number = await _agent_import(client, db, world)
    headers = await browser_headers(client, world.user("author").login)
    redact = await client.post(f"{world.base}{number}/passages/1/redact/", json={}, headers=headers)
    assert redact.status_code in (200, 201), redact.text
    verify = await client.post(f"{world.base}{number}/verify/", headers=headers)
    assert verify.status_code == 200, verify.text
    meeting = await meeting_of(db, world, number)
    meeting.media_deleted_by_id = world.user("author").id  # as a recording's delete records it
    meeting.media_deleted_at = datetime.now(UTC)
    await db.commit()
    await settle(db, world)
    return number


@pytest.mark.parametrize(
    ("who", "named"), [("member", True), ("grouped", True), ("outsider", False), ("member_agent", False)]
)
async def test_who_verified_and_who_redacted_follow_the_history_rule(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, named: bool
) -> None:
    number = await _verified_and_redacted(client, db_session, world)
    author = world.user("author")
    expected = (
        {"id": author.id, "login": author.login, "name": author.display_name}
        if named
        else {"id": None, "login": None, "name": "a project member"}
    )

    meeting = await call(client, world, who, "GET", f"{world.base}{number}/")
    assert meeting.status_code == 200, meeting.text
    assert meeting.json()["verified_by"] == expected
    assert meeting.json()["media_deleted_by"] == expected
    if not world.user(who).is_service_account:  # an agent has no browser session
        page = await client.get(
            f"/projects/{world.project.key}/meetings/{number}/",
            headers=await browser_headers(client, world.user(who).login),
        )
        assert page.status_code == 200, page.text
        assert (f"Verified by {author.display_name}" in page.text) is named

    redactions = await call(client, world, who, "GET", f"{world.base}{number}/redactions/")
    assert redactions.status_code == 200, redactions.text
    assert redactions.json()["items"][0]["user"] == expected

    rows = (await _revisions(client, world, who, number))["items"]
    assert {r["action"]: r["user"] for r in rows}["verify"] == expected


# ---------------------------------------------------------------------------
# Speaker mapping, the rule itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("who", "named"), [("member", True), ("outsider", False), ("member_agent", False)])
async def test_who_mapped_a_speaker_follows_the_history_rule(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, named: bool
) -> None:
    number = await _agent_import(client, db_session, world)
    url = f"{world.base}{number}/speakers/"
    speaker = (await call(client, world, "author", "GET", url)).json()["items"][0]
    mapped = await call(
        client, world, "agent_for_author", "PATCH", f"{url}{speaker['id']}/", json={"user_id": world.user("member").id}
    )
    assert mapped.status_code == 200, mapped.text
    await settle(db_session, world)
    row = (await call(client, world, who, "GET", url)).json()["items"][0]
    agent, author = _names(world)
    if named:
        assert (row["mapped_by_user"]["name"], row["on_behalf_of"]["name"]) == (agent, author)
    else:
        assert row["mapped_by_user"] == {"id": None, "login": None, "name": "an agent"}
        assert row["on_behalf_of"] == {"id": None, "login": None, "name": "a project member"}
    # Who the label is follows the user listing, as before.
    assert row["user"]["id"] == world.user("member").id


async def test_the_rule_refuses_an_agent_whose_person_is_inactive(db_session: AsyncSession, world: World) -> None:
    """``names_members`` itself fails closed, whatever authentication let through."""
    from specivo.services import acting_principal
    from specivo.services.acting_principal import ActingPrincipal, OnBehalfOfError
    from specivo.services.nameable_users import names_members

    agent = world.user("agent_inactive")
    world.user("gone").status = "locked"
    await db_session.commit()
    await settle(db_session, world)
    with acting_principal.bound(ActingPrincipal(actor_id=agent.id, on_behalf_of_id=agent.works_for_id)):
        with pytest.raises(OnBehalfOfError):
            await names_members(db_session, world.project.id, agent)


async def test_a_user_who_is_gone_reads_as_someone(db_session: AsyncSession, world: World) -> None:
    from specivo.services.meeting_participants import actors_out

    gone_id = 2_000_000_000
    for who in ("member", "outsider"):
        out = await actors_out(db_session, world.user(who), world.project.id, {gone_id})
        assert out[gone_id].model_dump() == {"id": None, "login": None, "name": "Someone"}
