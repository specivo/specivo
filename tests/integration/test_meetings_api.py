"""Meetings over REST: CRUD, validation, filters, links, external participants and the visibility matrix.

The matrix is driven through REST as non-admin users (an admin bypasses the
roles): the author, a user participant, a project member who is not a
participant, a project manager (``*``) who is not one, an admin, a member
without ``view_meetings``, a non-member, a key limited to another project, a
request without credentials, and service accounts working for a person. For
every refusal the meeting's title is absent from the body, and lists and
their counts differ between readers who may and may not open it.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.meeting import ExternalParticipant, Meeting, MeetingLink, MeetingParticipant
from specivo.models.project import EnabledModule
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.permission_service import clear_role_cache
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SECRET = "Restricted budget review"
OPEN = "Weekly planning"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MTA")


async def _restricted(client: AsyncClient, w: World) -> dict:
    participant = w.user("participant")
    return await create_meeting(
        client,
        w,
        title=SECRET,
        visibility="participants",
        participants=[{"user_id": participant.id}, {"user_id": w.user("agent").id}],
    )


# ---------------------------------------------------------------------------
# Create, read, numbering, time zones
# ---------------------------------------------------------------------------


async def test_create_numbers_and_keeps_the_time_zone(client: AsyncClient, world: World) -> None:
    first = await create_meeting(client, world)
    second = await create_meeting(client, world, title="Retrospective")
    assert first["ref"] == f"meeting:{world.project.key}/1"
    assert second["ref"] == f"meeting:{world.project.key}/2"
    assert first["timezone"] == "Asia/Bangkok"
    assert datetime.fromisoformat(first["starts_at"]) == datetime(2026, 12, 3, 3, 0, tzinfo=UTC)
    assert first["author"]["login"] == world.user("author").login
    assert first["status"] == "scheduled" and first["transcript_status"] == "none"

    read = await call(client, world, "member", "GET", f"{world.base}1/")
    assert read.status_code == 200
    assert datetime.fromisoformat(read.json()["starts_at"]) == datetime(2026, 12, 3, 3, 0, tzinfo=UTC)


async def test_an_offset_wins_over_the_zone(client: AsyncClient, world: World) -> None:
    body = await create_meeting(client, world, starts_at="2026-12-03T10:00:00+07:00", timezone="UTC")
    assert datetime.fromisoformat(body["starts_at"]) == datetime(2026, 12, 3, 3, 0, tzinfo=UTC)
    assert body["timezone"] == "UTC"


async def test_a_deleted_number_is_not_reused(client: AsyncClient, world: World) -> None:
    await create_meeting(client, world)
    second = await create_meeting(client, world)
    resp = await call(client, world, "deleter", "DELETE", f"{world.base}{second['number']}/")
    assert resp.status_code == 204
    third = await create_meeting(client, world)
    assert third["number"] == 3


async def test_validation(client: AsyncClient, world: World) -> None:
    bad_end = await call(
        client,
        world,
        "author",
        "POST",
        world.base,
        json={"title": OPEN, "starts_at": "2026-12-03T10:00:00Z", "ends_at": "2026-12-03T09:00:00Z"},
    )
    assert bad_end.status_code == 422
    assert bad_end.json()["errors"][0]["field"] == "ends_at"
    bad_zone = await call(
        client, world, "author", "POST", world.base, json={"title": OPEN, "starts_at": "2026-12-03", "timezone": "Mars"}
    )
    assert bad_zone.status_code == 422
    blank = await call(client, world, "author", "POST", world.base, json={"title": "  ", "starts_at": "2026-12-03"})
    assert blank.status_code == 422
    both = await call(
        client,
        world,
        "author",
        "POST",
        world.base,
        json={"title": OPEN, "starts_at": "2026-12-03", "participants": [{"user_id": 1, "external_name": "Kim"}]},
    )
    assert both.status_code == 422


async def test_update_with_lock_version_and_time_checks(client: AsyncClient, world: World) -> None:
    created = await create_meeting(client, world)
    url = f"{world.base}{created['number']}/"
    ok = await call(
        client,
        world,
        "author",
        "PATCH",
        url,
        json={"lock_version": created["lock_version"], "title": "Planning, moved", "ends_at": "2026-12-03T11:00:00"},
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["title"] == "Planning, moved"
    assert datetime.fromisoformat(body["ends_at"]) == datetime(2026, 12, 3, 4, 0, tzinfo=UTC)
    assert body["lock_version"] == created["lock_version"] + 1

    stale = await call(
        client, world, "author", "PATCH", url, json={"lock_version": created["lock_version"], "title": "X"}
    )
    assert stale.status_code == 409
    assert stale.json()["errors"][0]["code"] == "conflict_lock_version"

    before_start = await call(
        client,
        world,
        "author",
        "PATCH",
        url,
        json={"lock_version": body["lock_version"], "ends_at": "2026-12-03T09:00:00"},
    )
    assert before_start.status_code == 422
    cleared = await call(
        client, world, "author", "PATCH", url, json={"lock_version": body["lock_version"], "title": None}
    )
    assert cleared.status_code == 422


async def test_version_and_sprint_must_belong_to_the_project(client: AsyncClient, world: World) -> None:
    resp = await call(
        client,
        world,
        "author",
        "POST",
        world.base,
        json={"title": OPEN, "starts_at": "2026-12-03", "sprint_id": 999999},
    )
    assert resp.status_code == 422
    assert resp.json()["errors"][0]["field"] == "sprint_id"
    resp = await call(
        client,
        world,
        "author",
        "POST",
        world.base,
        json={"title": OPEN, "starts_at": "2026-12-03", "fixed_version_id": 999999},
    )
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------


async def test_filters_by_local_day_status_and_participant(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    member = world.user("member")
    member.timezone = "Asia/Bangkok"
    await db_session.commit()
    # 23:30 on the 3rd and 00:30 on the 4th in Bangkok: both on the 3rd in UTC.
    late = await create_meeting(client, world, title="Late on the third", starts_at="2026-12-03T23:30:00")
    early = await create_meeting(
        client,
        world,
        title="Early on the fourth",
        starts_at="2026-12-04T00:30:00",
        status="held",
        participants=[{"user_id": member.id}],
    )

    async def titles(**params: str) -> list[str]:
        resp = await call(client, world, "member", "GET", world.base, params=params)
        assert resp.status_code == 200, resp.text
        return [m["title"] for m in resp.json()["items"]]

    assert await titles(**{"from": "2026-12-04"}) == [early["title"]]
    assert await titles(to="2026-12-03") == [late["title"]]
    assert await titles(**{"from": "2026-12-03", "to": "2026-12-03"}) == [late["title"]]
    assert await titles(**{"from": "2026-12-03T16:30:00Z", "to": "2026-12-03T16:30:00Z"}) == [late["title"]]
    assert await titles(status="held") == [early["title"]]
    assert await titles(participant=str(member.id)) == [early["title"]]
    assert await titles(order="asc") == [late["title"], early["title"]]
    bad = await call(client, world, "member", "GET", world.base, params={"from": "tomorrow"})
    assert bad.status_code == 422


# ---------------------------------------------------------------------------
# The visibility matrix
# ---------------------------------------------------------------------------


async def _sees(client: AsyncClient, w: World, who: str, number: int) -> tuple[int, int, int, str]:
    """(status of the read, status of the list, its total, the bodies) for *who*."""
    one = await call(client, w, who, "GET", f"{w.base}{number}/")
    many = await call(client, w, who, "GET", w.base)
    total = many.json()["total_count"] if many.status_code == 200 else -1
    return one.status_code, many.status_code, total, one.text + many.text


@pytest.mark.parametrize(
    ("who", "read", "listed", "total"),
    [
        ("author", 200, 200, 2),
        ("participant", 200, 200, 2),
        ("admin", 200, 200, 2),
        ("member", 404, 200, 1),
        ("manager", 404, 200, 1),
        ("issues_only", 404, 404, -1),
        ("outsider", 404, 404, -1),
        ("scoped", 404, 404, -1),
        # A participant service account working for the member: bound by the member.
        ("agent", 404, 200, 1),
    ],
)
async def test_restricted_meeting_matrix(
    client: AsyncClient, world: World, who: str, read: int, listed: int, total: int
) -> None:
    await create_meeting(client, world, title=OPEN)
    restricted = await _restricted(client, world)
    status, list_status, count, bodies = await _sees(client, world, who, restricted["number"])
    assert (status, list_status, count) == (read, listed, total)
    if read != 200:
        assert SECRET not in bodies


async def test_project_meeting_needs_view_meetings(client: AsyncClient, world: World) -> None:
    created = await create_meeting(client, world, title=OPEN)
    for who, expected in (("member", 200), ("issues_only", 404), ("outsider", 404), ("scoped", 404)):
        resp = await call(client, world, who, "GET", f"{world.base}{created['number']}/")
        assert resp.status_code == expected, who
        if expected == 404:
            assert OPEN not in resp.text


async def test_without_credentials_nothing_is_served(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions

    world.project.is_public = True
    await db_session.commit()
    admin = world.user("admin")
    await set_anonymous_permissions(db_session, world.project, ["view_issues", "view_wiki"], admin)
    await set_anonymous_access_enabled(db_session, True, admin, confirmed_projects=[world.project.key])
    await db_session.commit()
    created = await create_meeting(client, world, title=OPEN)
    for path in (world.base, f"{world.base}{created['number']}/"):
        resp = await call(client, world, None, "GET", path)
        assert resp.status_code == 401
        assert OPEN not in resp.text
    # A signed-in non-member of the public project holds no view_meetings either.
    resp = await call(client, world, "outsider", "GET", world.base)
    assert resp.status_code == 404


async def test_writes_on_a_restricted_meeting_are_404_for_those_who_cannot_open_it(
    client: AsyncClient, world: World
) -> None:
    restricted = await _restricted(client, world)
    url = f"{world.base}{restricted['number']}/"
    for method, path, body in (
        ("PATCH", url, {"lock_version": 1, "title": "Renamed"}),
        ("PUT", f"{url}participants/", {"participants": []}),
        ("POST", f"{url}links/", {"target": "X-1"}),
        ("DELETE", url, None),
    ):
        resp = await call(client, world, "manager", method, path, json=body)
        assert resp.status_code == 404, (method, path)
        assert SECRET not in resp.text


async def test_view_without_manage_is_403(client: AsyncClient, world: World) -> None:
    created = await create_meeting(client, world)
    resp = await call(client, world, "member", "POST", world.base, json={"title": OPEN, "starts_at": "2026-12-03"})
    assert resp.status_code == 403
    url = f"{world.base}{created['number']}/"
    resp = await call(client, world, "member", "PATCH", url, json={"lock_version": 1, "title": "Other"})
    assert resp.status_code == 403
    resp = await call(client, world, "author", "DELETE", url)
    assert resp.status_code == 403


async def test_module_switched_off_hides_every_route(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    created = await create_meeting(client, world, title=OPEN)
    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == world.project.id, EnabledModule.name == "meetings")
    )
    await db_session.commit()
    clear_role_cache(db_session)
    url = f"{world.base}{created['number']}/"
    ext = f"/api/v1/projects/{world.project.key}/external-participants/"
    for who in ("author", "admin", "manager"):
        for method, path, body in (
            ("GET", world.base, None),
            ("POST", world.base, {"title": OPEN, "starts_at": "2026-12-03"}),
            ("GET", url, None),
            ("PATCH", url, {"lock_version": 1, "title": "Other"}),
            ("DELETE", url, None),
            ("PUT", f"{url}participants/", {"participants": []}),
            ("GET", f"{url}links/", None),
            ("POST", f"{url}links/", {"target": "X-1"}),
            ("GET", ext, None),
            ("POST", ext, {"name": "Guest"}),
        ):
            resp = await call(client, world, who, method, path, json=body)
            assert resp.status_code == 404, (who, method, path, resp.text)
            assert OPEN not in resp.text


# ---------------------------------------------------------------------------
# Agents acting for a person
# ---------------------------------------------------------------------------


async def test_agent_cannot_change_a_meeting_its_person_cannot_open(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    restricted = await _restricted(client, world)
    url = f"{world.base}{restricted['number']}/"
    # The agent itself is a participant and an editor, but it works for a member who may not
    # open the meeting: the meeting does not exist for it, for reads and writes alike.
    read = await call(client, world, "agent", "GET", url)
    assert read.status_code == 404 and SECRET not in read.text
    for method, path, body in (
        ("PATCH", url, {"lock_version": restricted["lock_version"], "title": "Renamed"}),
        ("PUT", f"{url}participants/", {"participants": []}),
        ("DELETE", url, None),
    ):
        resp = await call(client, world, "agent", method, path, json=body)
        assert resp.status_code == 404, (method, resp.text)
        assert SECRET not in resp.text
    assert (await call(client, world, "participant", "GET", url)).json()["title"] == SECRET
    # Creating needs manage_meetings, which the member lacks.
    resp = await call(client, world, "agent", "POST", world.base, json={"title": OPEN, "starts_at": "2026-12-03"})
    assert resp.status_code == 403
    assert resp.json()["errors"][0]["code"] == "on_behalf_of_not_permitted"
    refusals = await db_session.scalar(
        select(func.count())
        .select_from(SecurityAuditLog)
        .where(
            SecurityAuditLog.event_type == "on_behalf_of_refused", SecurityAuditLog.user_id == world.user("agent").id
        )
    )
    assert refusals and refusals >= 1


async def test_agent_participant_cannot_act_for_a_manager_who_may_not_open_the_meeting(
    client: AsyncClient, world: World
) -> None:
    """The person holds every meetings permission but is no participant: the meeting does not exist for the agent."""
    restricted = await create_meeting(
        client,
        world,
        title=SECRET,
        visibility="participants",
        participants=[{"user_id": world.user("agent_for_deleter").id}],
    )
    url = f"{world.base}{restricted['number']}/"
    read = await call(client, world, "agent_for_deleter", "GET", url)
    assert read.status_code == 404 and SECRET not in read.text
    issue_key = await _issue_for_links(client, world)
    for method, path, body in (
        ("PATCH", url, {"lock_version": restricted["lock_version"], "title": "Renamed"}),
        ("PUT", f"{url}participants/", {"participants": []}),
        ("POST", f"{url}links/", {"target": issue_key}),
        ("DELETE", url, None),
    ):
        resp = await call(client, world, "agent_for_deleter", method, path, json=body)
        assert resp.status_code == 404, (method, resp.text)
        assert SECRET not in resp.text
    assert (await call(client, world, "author", "GET", url)).json()["title"] == SECRET
    # The same account may change a meeting its person can open.
    open_meeting = await create_meeting(client, world, participants=[{"user_id": world.user("deleter").id}])
    resp = await call(
        client,
        world,
        "agent_for_deleter",
        "PATCH",
        f"{world.base}{open_meeting['number']}/",
        json={"lock_version": open_meeting["lock_version"], "location": "Room 2"},
    )
    assert resp.status_code == 200, resp.text


async def _issue_for_links(client: AsyncClient, world: World) -> str:
    """A new issue of the project, made by the manager; its key."""
    resp = await call(
        client,
        world,
        "manager",
        "POST",
        f"/api/v1/projects/{world.project.key}/issues/",
        json={"project_key": world.project.key, "subject": "Follow-up", "tracker_id": world.tracker_id},
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["key"])


async def test_agent_for_a_permitted_person_records_on_whose_behalf(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    participant = world.user("participant")
    created = await create_meeting(
        client,
        world,
        who="agent_for_author",
        participants=[{"user_id": participant.id}, {"external_name": "Dana Lee"}],
    )
    rows = (
        await db_session.execute(select(MeetingParticipant).where(MeetingParticipant.meeting_id == created["id"]))
    ).scalars()
    for row in rows:
        assert row.origin == "agent"
        assert row.created_by_id == world.user("agent_for_author").id
        assert row.created_on_behalf_of_id == world.user("author").id
        assert row.created_via_api_key_id is not None
    external = await db_session.scalar(select(ExternalParticipant).where(ExternalParticipant.name == "Dana Lee"))
    assert external is not None and external.created_on_behalf_of_id == world.user("author").id
    audit = await db_session.scalar(
        select(SecurityAuditLog).where(
            SecurityAuditLog.event_type == "meeting_created", SecurityAuditLog.resource_id == created["id"]
        )
    )
    assert audit is not None
    assert audit.details["on_behalf_of"] == world.user("author").id
    assert "Weekly planning" not in str(audit.details)


# ---------------------------------------------------------------------------
# Participants and external participants
# ---------------------------------------------------------------------------


async def test_external_participant_is_reused_by_name_in_any_case(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    first = await create_meeting(client, world, participants=[{"external_name": "Alex Kim", "role": "organizer"}])
    second = await create_meeting(client, world, participants=[{"external_name": "  alex   KIM "}])
    a = first["participants"][0]["external"]
    b = second["participants"][0]["external"]
    assert a["id"] == b["id"] and b["name"] == "Alex Kim"
    assert first["participants"][0]["role"] == "organizer"
    count = await db_session.scalar(
        select(func.count()).select_from(ExternalParticipant).where(ExternalParticipant.project_id == world.project.id)
    )
    assert count == 1

    ext = f"/api/v1/projects/{world.project.key}/external-participants/"
    listed = await call(client, world, "member", "GET", ext, params={"q": "kim"})
    assert [p["name"] for p in listed.json()["items"]] == ["Alex Kim"]
    dup = await call(client, world, "author", "POST", ext, json={"name": "ALEX KIM"})
    assert dup.status_code == 409
    in_use = await call(client, world, "author", "DELETE", f"{ext}{a['id']}/")
    assert in_use.status_code == 409
    assert (await call(client, world, "member", "POST", ext, json={"name": "Sam"})).status_code == 403


async def test_participants_are_replaced_and_unknown_users_refused(client: AsyncClient, world: World) -> None:
    participant, member = world.user("participant"), world.user("member")
    created = await create_meeting(client, world, participants=[{"user_id": participant.id}])
    url = f"{world.base}{created['number']}/participants/"
    resp = await call(
        client,
        world,
        "author",
        "PUT",
        url,
        json={"participants": [{"user_id": member.id, "role": "organizer"}, {"user_id": member.id}]},
    )
    assert resp.status_code == 200, resp.text
    people = resp.json()["participants"]
    assert [(p["user"]["id"], p["role"]) for p in people] == [(member.id, "organizer")]
    unknown = await call(client, world, "author", "PUT", url, json={"participants": [{"user_id": 99999999}]})
    assert unknown.status_code == 422
    other_project = await call(
        client, world, "author", "PUT", url, json={"participants": [{"external_participant_id": 99999999}]}
    )
    assert other_project.status_code == 422


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------


async def test_links_to_issues(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    visible = await add_issue(db_session, world, "Visible")
    hidden = await add_issue(db_session, world, "Hidden", private_by="manager")
    created = await create_meeting(client, world)
    url = f"{world.base}{created['number']}/links/"
    key = f"{world.project.key}-{visible.sequence_number}"
    ok = await call(client, world, "author", "POST", url, json={"target": key})
    assert ok.status_code == 201, ok.text
    # Through an API key a link is the act of an agent, even with a person's own key.
    assert (ok.json()["target_ref"], ok.json()["origin"]) == (key, "agent")
    again = await call(client, world, "author", "POST", url, json={"target": key.lower()})
    assert again.status_code == 422
    assert again.json()["errors"][0]["code"] == "link_exists"
    hidden_key = f"{world.project.key}-{hidden.sequence_number}"
    refused = await call(client, world, "author", "POST", url, json={"target": hidden_key})
    assert refused.status_code == 404
    assert "Hidden subject" not in refused.text
    missing = await call(client, world, "author", "POST", url, json={"target": "NOPE-1"})
    assert missing.status_code == 404

    # The manager links the hidden issue; the author's read leaves it out, uncounted.
    await call(client, world, "manager", "POST", url, json={"target": hidden_key})
    author_links = await call(client, world, "author", "GET", url)
    assert [link["target_ref"] for link in author_links.json()] == [key]
    assert "Hidden subject" not in author_links.text
    manager_links = await call(client, world, "manager", "GET", url)
    assert len(manager_links.json()) == 2
    stored = await db_session.scalar(select(func.count()).select_from(MeetingLink))
    assert stored == 2
    # A link to an issue the author cannot see cannot be removed by them: it does not exist for them.
    hidden_link = next(link for link in manager_links.json() if link["target_ref"] == hidden_key)
    gone = await call(client, world, "author", "DELETE", f"{url}{hidden_link['id']}/")
    assert gone.status_code == 404
    mine = next(link for link in manager_links.json() if link["target_ref"] == key)
    assert (await call(client, world, "author", "DELETE", f"{url}{mine['id']}/")).status_code == 204


async def test_delete_cascades(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    issue = await add_issue(db_session, world, "Linked")
    created = await create_meeting(
        client, world, participants=[{"user_id": world.user("member").id}, {"external_name": "Guest Person"}]
    )
    await call(
        client,
        world,
        "author",
        "POST",
        f"{world.base}{created['number']}/links/",
        json={"target": f"{world.project.key}-{issue.sequence_number}"},
    )
    resp = await call(client, world, "deleter", "DELETE", f"{world.base}{created['number']}/")
    assert resp.status_code == 204
    assert (await call(client, world, "deleter", "GET", f"{world.base}{created['number']}/")).status_code == 404
    for model in (MeetingParticipant, MeetingLink):
        assert await db_session.scalar(select(func.count()).select_from(model)) == 0
    assert await db_session.scalar(select(func.count()).select_from(Meeting).where(Meeting.id == created["id"])) == 0


# ---------------------------------------------------------------------------
# Review fixes: detaching, external participants, agents after the write
# ---------------------------------------------------------------------------


async def _wiki_page(db_session: AsyncSession, world: World, title: str) -> str:
    from specivo.services.wiki_service import WikiService

    page, _content = await WikiService().create_page(
        db_session, world.project.id, title, "Notes", world.user("manager")
    )
    await db_session.commit()
    return f"wiki:{world.project.key}/{page.slug}"


async def test_detaching_needs_the_same_rights_as_attaching(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    issue = await add_issue(db_session, world, "Shared")
    page_ref = await _wiki_page(db_session, world, "Meeting notes page")
    created = await create_meeting(client, world)
    url = f"{world.base}{created['number']}/links/"
    for target in (f"{world.project.key}-{issue.sequence_number}", page_ref):
        resp = await call(client, world, "author", "POST", url, json={"target": target})
        assert resp.status_code == 201, resp.text
        # Attaching needs the right to change the target too.
        refused = await call(client, world, "meeting_only", "POST", url, json={"target": target})
        assert refused.status_code == 403
    links = (await call(client, world, "meeting_only", "GET", url)).json()
    assert len(links) == 2
    for link in links:
        for who, code in (
            ("meeting_only", "permission_denied"),
            ("agent_for_meeting_only", "on_behalf_of_not_permitted"),
        ):
            resp = await call(client, world, who, "DELETE", f"{url}{link['id']}/")
            assert resp.status_code == 403, (who, link["target_type"], resp.text)
            assert resp.json()["errors"][0]["code"] == code
    assert await db_session.scalar(select(func.count()).select_from(MeetingLink)) == 2


async def test_external_participant_of_a_restricted_meeting_is_hidden_and_locked(
    client: AsyncClient, world: World
) -> None:
    hidden_name, open_name = "Hidden Counsel", "Open Guest"
    await create_meeting(
        client,
        world,
        title=SECRET,
        visibility="participants",
        participants=[{"user_id": world.user("participant").id}, {"external_name": hidden_name}],
    )
    await create_meeting(client, world, participants=[{"external_name": open_name}])
    ext = f"/api/v1/projects/{world.project.key}/external-participants/"
    as_participant = await call(client, world, "participant", "GET", ext)
    hidden = next(p for p in as_participant.json()["items"] if p["name"] == hidden_name)
    unused = (await call(client, world, "author", "POST", ext, json={"name": "Unused Person"})).json()

    for params in ({}, {"q": "counsel"}):
        listed = await call(client, world, "member", "GET", ext, params=params)
        assert listed.status_code == 200
        assert hidden_name not in listed.text
    member_list = (await call(client, world, "member", "GET", ext)).json()
    assert member_list["total_count"] == 2  # the open guest and the unused person
    detail = await call(client, world, "member", "GET", f"{ext}{hidden['id']}/")
    assert detail.status_code == 404 and hidden_name not in detail.text
    assert hidden_name in (await call(client, world, "participant", "GET", ext, params={"q": "counsel"})).text
    assert (await call(client, world, "participant", "GET", f"{ext}{hidden['id']}/")).status_code == 200

    # The manager may manage meetings but cannot open the restricted one: 404 for changing the person.
    for method, body in (("PATCH", {"organisation": "Renamed Ltd"}), ("DELETE", None)):
        resp = await call(client, world, "manager", method, f"{ext}{hidden['id']}/", json=body)
        assert resp.status_code == 404 and hidden_name not in resp.text
    ok = await call(client, world, "manager", "PATCH", f"{ext}{unused['id']}/", json={"organisation": "Acme"})
    assert ok.status_code == 200 and ok.json()["organisation"] == "Acme"
    # Naming the hidden person by id in a meeting is refused like an unknown one.
    resp = await call(
        client,
        world,
        "manager",
        "POST",
        world.base,
        json={"title": OPEN, "starts_at": "2026-12-03", "participants": [{"external_participant_id": hidden["id"]}]},
    )
    assert resp.status_code == 422 and hidden_name not in resp.text


async def test_agent_cannot_leave_its_person_unable_to_open_the_meeting(client: AsyncClient, world: World) -> None:
    author = world.user("author")
    # Create a restricted meeting without the person: the account (author of it) could open it, the person not.
    resp = await call(
        client,
        world,
        "agent_for_deleter",
        "POST",
        world.base,
        json={"title": SECRET, "starts_at": "2026-12-03", "visibility": "participants"},
    )
    assert resp.status_code == 403 and resp.json()["errors"][0]["code"] == "on_behalf_of_not_permitted"
    listed = await call(client, world, "admin", "GET", world.base)
    assert SECRET not in listed.text

    agent_id = world.user("agent_for_deleter").id
    created = await create_meeting(
        client, world, participants=[{"user_id": world.user("deleter").id}, {"user_id": agent_id}]
    )
    url = f"{world.base}{created['number']}/"
    resp = await call(
        client,
        world,
        "agent_for_deleter",
        "PATCH",
        url,
        json={"lock_version": created["lock_version"], "visibility": "participants"},
    )
    assert resp.status_code == 200  # the person is a participant, so still a reader
    resp = await call(
        client,
        world,
        "agent_for_deleter",
        "PUT",
        f"{url}participants/",
        json={"participants": [{"user_id": author.id}, {"user_id": agent_id}]},
    )
    # The account would still see it, the person it works for would not.
    assert resp.status_code == 403 and resp.json()["errors"][0]["code"] == "on_behalf_of_not_permitted"
    still = await call(client, world, "deleter", "GET", url)
    assert still.status_code == 200


async def test_replacing_participants_moves_the_lock_version(client: AsyncClient, world: World) -> None:
    created = await create_meeting(client, world)
    url = f"{world.base}{created['number']}/"
    put = await call(
        client,
        world,
        "author",
        "PUT",
        f"{url}participants/",
        json={"participants": [{"user_id": world.user("member").id}]},
    )
    assert put.json()["lock_version"] > created["lock_version"]
    stale = await call(
        client, world, "author", "PATCH", url, json={"lock_version": created["lock_version"], "title": "X"}
    )
    assert stale.status_code == 409


async def _hidden_guest(client: AsyncClient, world: World, db_session: AsyncSession, name: str) -> ExternalParticipant:
    """A guest who takes part only in a restricted meeting of the author, the participant and the deleter's agent."""
    await create_meeting(
        client,
        world,
        title=SECRET,
        visibility="participants",
        participants=[
            {"user_id": world.user("participant").id},
            {"user_id": world.user("agent_for_deleter").id},
            {"external_name": name},
        ],
    )
    hidden = await db_session.scalar(select(ExternalParticipant).where(ExternalParticipant.name == name))
    assert hidden is not None
    hidden.organisation = "Confidential Partner Ltd"
    await db_session.commit()
    return hidden


async def _uses(db_session: AsyncSession, external_id: int) -> int:
    return int(
        await db_session.scalar(
            select(func.count())
            .select_from(MeetingParticipant)
            .where(MeetingParticipant.external_participant_id == external_id)
        )
        or 0
    )


async def test_naming_a_hidden_namesake_creates_a_separate_person_and_reveals_nothing(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    hidden = await _hidden_guest(client, world, db_session, "Somchai P.")

    def shape(body: dict) -> dict:
        [person] = body["participants"]
        external = dict(person["external"])
        external.pop("id"), external.pop("name")
        return {"role": person["role"], "user": person["user"], "external": external}

    named = await create_meeting(client, world, who="deleter", participants=[{"external_name": "somchai p."}])
    fresh = await create_meeting(client, world, who="deleter", participants=[{"external_name": "Brand New Person"}])
    got = named["participants"][0]["external"]
    assert got["id"] != hidden.id
    assert "Confidential Partner Ltd" not in str(named)
    assert shape(named) == shape(fresh)
    assert await _uses(db_session, hidden.id) == 1
    # The directory endpoint does the same: no 409 for a name the caller cannot see.
    ext = f"/api/v1/projects/{world.project.key}/external-participants/"
    created = await call(client, world, "deleter", "POST", ext, json={"name": "Somchai P."})
    assert created.status_code == 409  # the caller's own "somchai p." from above is visible to them
    other = await call(client, world, "manager", "POST", ext, json={"name": "SOMCHAI P."})
    assert other.status_code == 409  # the manager can open the deleter's project meeting too
    # The author sees both namesakes and gets the oldest, the one of their restricted meeting.
    again = await create_meeting(client, world, participants=[{"external_name": "Somchai P."}])
    assert again["participants"][0]["external"]["id"] == hidden.id


async def test_an_agent_cannot_name_by_id_a_guest_its_person_cannot_see(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    hidden = await _hidden_guest(client, world, db_session, "Hidden Adviser")
    # The account itself is in that meeting, but the deleter it works for cannot open it: the
    # guest is hidden from the account too, as the meeting is.
    detail = await call(
        client,
        world,
        "agent_for_deleter",
        "GET",
        f"/api/v1/projects/{world.project.key}/external-participants/{hidden.id}/",
    )
    assert detail.status_code == 404 and "Hidden Adviser" not in detail.text

    async def attempt(external_id: int) -> tuple[int, dict]:
        resp = await call(
            client,
            world,
            "agent_for_deleter",
            "POST",
            world.base,
            json={"title": OPEN, "starts_at": "2026-12-03", "participants": [{"external_participant_id": external_id}]},
        )
        return resp.status_code, resp.json()["errors"][0]

    assert await attempt(hidden.id) == await attempt(99999999)
    assert (await attempt(hidden.id))[0] == 422
    assert await _uses(db_session, hidden.id) == 1


# ---------------------------------------------------------------------------
# Live updates and API keys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["scoped", "member", "agent"])
async def test_an_api_key_gets_no_live_channel(client: AsyncClient, world: World, who: str) -> None:
    """Meeting live events reach browser sessions only: no key, limited to a project or not, gets a ticket.

    So a key limited to one project can never receive an event about a meeting
    of another project through the WebSocket; REST, MCP and webhooks carry no
    meeting events.
    """
    await _restricted(client, world)
    resp = await call(client, world, who, "POST", "/api/v1/realtime/ticket/")
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == "realtime_browser_only"
    assert "ticket" not in resp.json()
    assert SECRET not in resp.text
