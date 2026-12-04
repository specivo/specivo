"""An agent acting for a person: meeting notifications, a lost person, and the audit of hidden writes.

Driven through REST as non-admin users (the administrator only deactivates and
reassigns), on the meetings world:

- **Notifications.** A service account that takes part in a restricted meeting
  its person may not open gets no notification row about it, and the row is
  left out of the unread count and the per-kind counts; it cannot be read or
  marked by id. The participant's own session and an agent whose person may
  open the meeting still see and count theirs.
- **A person who is gone.** An agent whose person is deactivated opens nothing
  and writes nothing (403 ``on_behalf_of_inactive``, audited), on meetings and
  on issues alike, until the person is back or an administrator reassigns it.
  Deleting the person is refused while an agent works for them, so the agent
  never turns autonomous; what it writes afterwards is still stamped on the
  person's behalf.
- **Audit of a hidden write.** A write by an agent on a meeting only its
  person may not open answers 404, and still writes the same audit row as a
  403 ``on_behalf_of_not_permitted`` refusal, field by field.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.auth import ApiKey
from specivo.models.meeting import Meeting, MeetingLink
from specivo.models.notification import Notification
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services import acting_principal, transcript_access
from specivo.services.api_key_scope import end_scope_context, start_scope_context
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import TEST_PASSWORD, ServiceAccountFactory, UserFactory
from tests.integration.meeting_world import (
    World,
    add_issue,
    build_world,
    call,
    create_meeting,
    forget_audit_throttle,
    join,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SECRET = "Quarterly merger briefing"
OPEN = "Open planning sync"
NOTIFICATIONS = "/api/v1/notifications/"
COUNTS = "/api/v1/notifications/counts/"
#: The participants of both meetings; ``member`` (the person ``agent`` and ``viewer_agent`` work for) is in neither.
PARTICIPANTS = ("participant", "deleter", "agent", "agent_for_deleter", "viewer_agent")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "MAF")
    # A person (an Editor) referenced by nothing but their membership and their agent, so deleting them
    # can only be refused by the agent's reference.
    editor = (await db_session.execute(select(Role).where(Role.name == "MAF Editor"))).scalar_one()
    solo = UserFactory.build(login="maf_solo", display_name="MAF solo", status="active")
    db_session.add(solo)
    await db_session.flush()
    agent_for_solo = ServiceAccountFactory.build(
        login="maf_agent_solo", display_name="MAF agent for solo", status="active", works_for_id=solo.id
    )
    db_session.add(agent_for_solo)
    await db_session.flush()
    await join(db_session, solo, w.project, editor)
    await join(db_session, agent_for_solo, w.project, editor)
    _key, raw = await ApiKeyService().create_key(
        db_session, agent_for_solo.id, "maf-agent-solo", scopes=None, check_scope_access=False
    )
    w.users["solo"] = solo
    w.users["agent_for_solo"] = agent_for_solo
    w.keys["agent_for_solo"] = raw
    # An agent that may only read meetings, working for ``member`` like ``agent``.
    viewer = (await db_session.execute(select(Role).where(Role.name == "MAF Viewer"))).scalar_one()
    viewer_agent = ServiceAccountFactory.build(
        login="maf_viewer_agent", display_name="MAF viewer agent", status="active", works_for_id=w.user("member").id
    )
    db_session.add(viewer_agent)
    await db_session.flush()
    await join(db_session, viewer_agent, w.project, viewer)
    _key, raw = await ApiKeyService().create_key(
        db_session, viewer_agent.id, "maf-viewer-agent", scopes=None, check_scope_access=False
    )
    w.users["viewer_agent"] = viewer_agent
    w.keys["viewer_agent"] = raw
    await db_session.commit()
    clear_role_cache(db_session)
    return w


async def _meetings(client: AsyncClient, w: World) -> tuple[dict, dict]:
    """A restricted meeting and an open one, with the same user participants."""
    people = [{"user_id": w.user(name).id} for name in PARTICIPANTS]
    restricted = await create_meeting(client, w, title=SECRET, visibility="participants", participants=people)
    opened = await create_meeting(client, w, title=OPEN, participants=people)
    return restricted, opened


async def _session(client: AsyncClient, w: World, name: str) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login/", json={"login": w.user(name).login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _refusals(db: AsyncSession, user: User) -> list[SecurityAuditLog]:
    stmt = (
        select(SecurityAuditLog)
        .where(SecurityAuditLog.event_type == "on_behalf_of_refused", SecurityAuditLog.user_id == user.id)
        .order_by(SecurityAuditLog.id)
        .execution_options(populate_existing=True)
    )
    return list((await db.execute(stmt)).scalars())


def _issue_url(w: World, name: str) -> str:
    return f"/api/v1/issues/{w.project.key}-{w.issues[name].sequence_number}/"


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------


async def test_an_agent_gets_no_notification_row_or_count_for_a_meeting_its_person_cannot_open(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    restricted, _opened = await _meetings(client, world)

    listed = await call(client, world, "agent", "GET", NOTIFICATIONS, params={"state": "all"})
    assert listed.status_code == 200, listed.text
    assert SECRET not in listed.text
    body = listed.json()
    rows = [item for item in body["items"] if item["kind"] == "meeting"]
    assert len(rows) == 1
    assert rows[0]["accessible"] is True and rows[0]["subject"]["title"] == OPEN
    assert body["unread_count"] == 1
    counts = (await call(client, world, "agent", "GET", COUNTS)).json()
    assert counts["total"] == 1 and counts["by_kind"]["meeting"] == 1
    assert sum(counts["by_kind"].values()) == 1

    # The hidden row exists, but is not the agent's to read or change.
    hidden = await db_session.scalar(
        select(Notification.id).where(
            Notification.user_id == world.user("agent").id, Notification.meeting_id == restricted["id"]
        )
    )
    assert hidden is not None
    for method, kw in (("GET", {}), ("PATCH", {"json": {"read": True}})):
        resp = await call(client, world, "agent", method, f"{NOTIFICATIONS}{hidden}/", **kw)
        assert resp.status_code == 404, (method, resp.text)
        assert SECRET not in resp.text
    bulk = await call(
        client, world, "agent", "POST", f"{NOTIFICATIONS}bulk/", json={"action": "read", "filter": {"state": "all"}}
    )
    assert bulk.status_code == 200, bulk.text
    assert bulk.json() == {"updated": 1, "unread_count": 0}
    row = await db_session.get(Notification, hidden, populate_existing=True)
    assert row is not None and row.read_at is None

    # An agent whose person may open the meeting, and the participant's own session, see and count both.
    q_session = await _session(client, world, "deleter")
    for who in ("agent_for_deleter", q_session):
        headers = who if isinstance(who, dict) else {"Authorization": f"Bearer {world.keys[who]}"}
        resp = await client.get(NOTIFICATIONS, headers=headers, params={"state": "all"})
        assert resp.status_code == 200, resp.text
        assert SECRET in resp.text and OPEN in resp.text
        assert len(resp.json()["items"]) == 2 and resp.json()["unread_count"] == 2
        counts = (await client.get(COUNTS, headers=headers)).json()
        assert counts["total"] == 2 and counts["by_kind"]["meeting"] == 2


# ---------------------------------------------------------------------------
# A person who is deactivated or deleted
# ---------------------------------------------------------------------------


async def test_an_agent_whose_person_is_deactivated_opens_and_writes_nothing(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    _restricted, opened = await _meetings(client, world)
    await add_issue(db_session, world, "Roadmap")
    meeting_url = f"{world.base}{opened['number']}/"
    issue_url = _issue_url(world, "Roadmap")
    for path in (meeting_url, issue_url):
        assert (await call(client, world, "agent_for_author", "GET", path)).status_code == 200

    resp = await call(client, world, "admin", "POST", f"/api/v1/admin/users/{world.user('author').id}/deactivate/")
    assert resp.status_code == 200, resp.text
    before = len(await _refusals(db_session, world.user("agent_for_author")))

    target = f"{world.project.key}-{world.issues['Roadmap'].sequence_number}"
    for method, path, kw in (
        ("GET", meeting_url, {}),
        ("GET", world.base, {}),
        ("GET", issue_url, {}),
        ("GET", f"/api/v1/projects/{world.project.key}/issues/", {}),
        ("PATCH", issue_url, {"json": {"subject": "Renamed by the agent"}}),
        ("POST", f"{meeting_url}links/", {"json": {"target": target}}),
    ):
        resp = await call(client, world, "agent_for_author", method, path, **kw)
        assert resp.status_code == 403, (method, path, resp.text)
        assert resp.json()["errors"][0]["code"] == "on_behalf_of_inactive"
        assert OPEN not in resp.text and "Roadmap" not in resp.text
    # Six refusals of one agent, key and reason in a minute: one row (the audit is throttled).
    [refusal] = (await _refusals(db_session, world.user("agent_for_author")))[before:]
    assert refusal.details["reason"] == "on_behalf_of_inactive"
    assert refusal.details["on_behalf_of"] == world.user("author").id
    assert (await db_session.scalar(select(MeetingLink.id).where(MeetingLink.meeting_id == opened["id"]))) is None
    # Another agent, whose person is active, is untouched.
    assert (await call(client, world, "agent_for_deleter", "GET", meeting_url)).status_code == 200

    # An administrator signed in reassigns the agent: it acts for the new person, never autonomously.
    from specivo.core.config import get_settings
    from specivo.services.auth_service import _make_access_token

    resp = await client.put(
        f"/api/v1/admin/users/{world.user('agent_for_author').id}/works-for/",
        json={"works_for_id": world.user("deleter").id},
        headers={"Authorization": f"Bearer {_make_access_token(world.user('admin'), get_settings())}"},
    )
    assert resp.status_code == 200, resp.text
    resp = await call(client, world, "agent_for_author", "POST", f"{meeting_url}links/", json={"target": target})
    assert resp.status_code == 201, resp.text
    link = await db_session.get(MeetingLink, resp.json()["id"])
    assert link is not None
    assert link.created_on_behalf_of_id == world.user("deleter").id and link.created_autonomous is False


async def test_an_agent_whose_person_is_locked_is_refused_and_back_once_unlocked(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Roadmap")
    url = _issue_url(world, "Roadmap")
    world.user("author").status = "locked"
    await db_session.commit()
    resp = await call(client, world, "agent_for_author", "GET", url)
    assert resp.status_code == 403 and resp.json()["errors"][0]["code"] == "on_behalf_of_inactive"
    world.user("author").status = "active"
    await db_session.commit()
    assert (await call(client, world, "agent_for_author", "GET", url)).status_code == 200


async def test_deleting_an_agents_person_is_refused_and_the_agent_stays_bound(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    _restricted, opened = await _meetings(client, world)
    await add_issue(db_session, world, "Roadmap")
    solo_id, agent_id = world.user("solo").id, world.user("agent_for_solo").id
    issue_url = _issue_url(world, "Roadmap")
    target = f"{world.project.key}-{world.issues['Roadmap'].sequence_number}"
    links_url = f"{world.base}{opened['number']}/links/"

    with pytest.raises(IntegrityError, match="fk_users_works_for_id"):
        await db_session.execute(delete(User).where(User.id == solo_id))
    await db_session.rollback()

    agent = await db_session.get(User, agent_id, populate_existing=True)
    assert agent is not None and agent.works_for_id == solo_id
    # The agent still works for its person: what it writes is stamped on their behalf, never autonomous.
    assert (await call(client, world, "agent_for_solo", "GET", issue_url)).status_code == 200
    resp = await call(client, world, "agent_for_solo", "POST", links_url, json={"target": target})
    assert resp.status_code == 201, resp.text
    link = await db_session.get(MeetingLink, resp.json()["id"], populate_existing=True)
    assert link is not None
    assert link.created_by_id == agent_id
    assert link.created_on_behalf_of_id == solo_id and link.created_autonomous is False


# ---------------------------------------------------------------------------
# The audit of a write on a hidden meeting
# ---------------------------------------------------------------------------

_SAME = ("event_type", "user_id", "project_id", "permission", "ip_address", "user_agent", "resource_type")


async def test_a_refused_write_on_a_hidden_meeting_is_404_and_audited_like_a_403_refusal(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    restricted, _opened = await _meetings(client, world)
    url = f"{world.base}{restricted['number']}/"
    agent = world.user("agent")
    start = len(await _refusals(db_session, agent))

    # Reads that answer 404 are not refusals of a write: nothing is audited.
    assert (await call(client, world, "agent", "GET", url)).status_code == 404
    assert len(await _refusals(db_session, agent)) == start

    resp = await call(
        client, world, "agent", "PATCH", url, json={"lock_version": restricted["lock_version"], "title": "X"}
    )
    assert resp.status_code == 404, resp.text
    assert resp.json()["errors"][0]["code"] == "not_found"
    assert SECRET not in resp.text
    [hidden] = (await _refusals(db_session, agent))[start:]
    await forget_audit_throttle()

    # The reference: a 403 refusal of the same agent elsewhere (its person may not manage meetings).
    resp = await call(client, world, "agent", "POST", world.base, json={"title": OPEN, "starts_at": "2026-12-03"})
    assert resp.status_code == 403 and resp.json()["errors"][0]["code"] == "on_behalf_of_not_permitted"
    [reference] = (await _refusals(db_session, agent))[start + 1 :]

    for name in _SAME:
        assert getattr(hidden, name) == getattr(reference, name), name
    assert hidden.event_type == "on_behalf_of_refused"
    assert hidden.permission == "manage_meetings"
    assert hidden.project_id == world.project.id
    assert hidden.ip_address and hidden.request_id and reference.request_id
    assert hidden.request_id != reference.request_id
    assert hidden.resource_id is None and reference.resource_id is None
    assert hidden.details == reference.details
    key_id = await db_session.scalar(select(ApiKey.id).where(ApiKey.user_id == agent.id))
    assert hidden.details == {
        "reason": "on_behalf_of_not_permitted",
        "on_behalf_of": world.user("member").id,
        "api_key_id": key_id,
    }

    # Another hidden write is audited too; a delete is not, since the account itself lacks delete_meetings
    # (its own refusal, not its person's). The meeting is unchanged.
    for method, path, body in (
        ("PUT", f"{url}participants/", {"participants": []}),
        ("DELETE", url, None),
    ):
        await forget_audit_throttle()
        resp = await call(client, world, "agent", method, path, json=body)
        assert resp.status_code == 404, (method, resp.text)
    rows = (await _refusals(db_session, agent))[start + 2 :]
    assert [row.permission for row in rows] == ["manage_meetings"]
    meeting = await db_session.get(Meeting, restricted["id"], populate_existing=True)
    assert meeting is not None and meeting.title == SECRET


async def test_a_404_write_is_not_audited_when_the_agent_could_not_open_the_meeting_itself(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """``agent_for_author`` is no participant: the 404 is the account's own, not a refusal on behalf of anyone."""
    restricted, _opened = await _meetings(client, world)
    url = f"{world.base}{restricted['number']}/"
    who = world.user("agent_for_author")
    start = len(await _refusals(db_session, who))
    resp = await call(client, world, "agent_for_author", "PATCH", url, json={"lock_version": 1, "title": "X"})
    assert resp.status_code == 404
    assert len(await _refusals(db_session, who)) == start


async def test_a_404_write_is_not_audited_when_the_agent_lacks_the_permission_itself(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """``viewer_agent`` opens the meeting alone but may not manage meetings: its own refusal, not its person's."""
    restricted, _opened = await _meetings(client, world)
    url = f"{world.base}{restricted['number']}/"
    who = world.user("viewer_agent")
    start = len(await _refusals(db_session, who))
    resp = await call(client, world, "viewer_agent", "PATCH", url, json={"lock_version": 1, "title": "X"})
    assert resp.status_code == 404
    assert len(await _refusals(db_session, who)) == start


async def test_the_transcript_recheck_refuses_once_the_person_is_deactivated(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """The import's recheck under the row lock reads the person afresh: deactivated meanwhile, refused."""
    _restricted, opened = await _meetings(client, world)
    agent, author = world.user("agent_for_author"), world.user("author")
    key = (await db_session.execute(select(ApiKey).where(ApiKey.user_id == agent.id))).scalar_one()
    principal = acting_principal.ActingPrincipal(actor_id=agent.id, api_key_id=key.id, on_behalf_of_id=author.id)
    scope = start_scope_context()
    try:
        with acting_principal.bound(principal):
            project, meeting = await transcript_access.authorize(db_session, world.project.key, opened["number"], agent)
            assert meeting.id == opened["id"]
            author.status = "deactivated"
            await db_session.flush()
            with pytest.raises(acting_principal.OnBehalfOfError) as refused:
                await transcript_access.recheck(db_session, project.id, opened["number"], agent)
    finally:
        end_scope_context(scope)
    assert refused.value.code == "on_behalf_of_inactive"
