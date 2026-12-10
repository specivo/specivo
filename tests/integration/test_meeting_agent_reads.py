"""Meeting reads by an agent acting for a person are bound by that person too.

A service account working for a person reads a meeting only when both may
open it; otherwise the meeting does not exist for it (404, left out of lists
and counts). Driven through REST as non-admin users, over every read path:
the list (count and pages), the participant filter, detail, links, passages
and their search, transcript preview, the external-participant directory and
notifications naming the meeting (left out of the agent's list and counts).

The cast, on a restricted meeting with a transcript holding :data:`PHRASE`:

- ``agent`` (S): a participant, working for ``member`` (P), who is not;
- ``agent_for_deleter`` (T): a participant, working for ``deleter`` (Q), who is;
- ``autonomous``: a participant service account that works for nobody.

For every refusal neither :data:`SECRET` (the title) nor :data:`PHRASE` nor
the hidden external participant's name is in the response body, and every
"absent" assertion is paired with the same call succeeding for a reader who
may open the meeting.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.meeting import Meeting
from specivo.models.role import Role
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import TEST_PASSWORD, ServiceAccountFactory
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting, join

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SECRET = "Quarterly merger briefing"
PHRASE = "Saffron lighthouse protocol"
HIDDEN_GUEST = "Orchid Counsel Wattana"
VTT = (
    "WEBVTT\n\n"
    f"00:00:01.000 --> 00:00:04.000\n<v Nok Sriwan>The {PHRASE} starts on Monday.</v>\n\n"
    "00:00:04.500 --> 00:00:06.000\n<v Alex Kim>Agreed.</v>\n"
).encode()

#: Agents that may not read the meeting for their person, and those that may.
REFUSED = ("agent",)
ALLOWED = ("agent_for_deleter", "autonomous", "agent_for_admin")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "MAR")
    autonomous = ServiceAccountFactory.build(login="mar_autonomous", display_name="MAR autonomous", status="active")
    db_session.add(autonomous)
    await db_session.flush()
    editor = (await db_session.execute(select(Role).where(Role.name == "MAR Editor"))).scalar_one()
    await join(db_session, autonomous, w.project, editor)
    _key, raw = await ApiKeyService().create_key(
        db_session, autonomous.id, "mar-autonomous", scopes=None, check_scope_access=False
    )
    w.users["autonomous"] = autonomous
    w.keys["autonomous"] = raw
    # A participant working for an administrator (the admin branch of the read rule).
    for_admin = ServiceAccountFactory.build(
        login="mar_agent_admin", display_name="MAR agent for admin", status="active", works_for_id=w.user("admin").id
    )
    db_session.add(for_admin)
    await db_session.flush()
    await join(db_session, for_admin, w.project, editor)
    _key, raw = await ApiKeyService().create_key(
        db_session, for_admin.id, "mar-agent-admin", scopes=None, check_scope_access=False
    )
    w.users["agent_for_admin"] = for_admin
    w.keys["agent_for_admin"] = raw
    await db_session.commit()
    clear_role_cache(db_session)
    return w


def _participants(w: World, *names: str) -> list[dict]:
    return [{"user_id": w.user(n).id} for n in names]


#: The meeting's user participants; ``member`` (P) is not one of them.
PARTICIPANTS = ("participant", "deleter", "agent", "agent_for_deleter", "autonomous", "agent_for_admin")


async def _restricted(client: AsyncClient, w: World, db: AsyncSession) -> int:
    """The restricted meeting: participants, a hidden guest, a linked issue and the transcript."""
    meeting = await create_meeting(
        client,
        w,
        title=SECRET,
        visibility="participants",
        participants=[*_participants(w, *PARTICIPANTS), {"external_name": HIDDEN_GUEST}],
    )
    number = int(meeting["number"])
    issue = await add_issue(db, w, "Linked")
    resp = await call(
        client,
        w,
        "author",
        "POST",
        f"{w.base}{number}/links/",
        json={"target": f"{w.project.key}-{issue.sequence_number}"},
    )
    assert resp.status_code == 201, resp.text
    resp = await call(
        client, w, "author", "POST", f"{w.base}{number}/transcript/", files={"file": ("call.vtt", VTT, "text/vtt")}
    )
    assert resp.status_code == 201, resp.text
    return number


async def _session(client: AsyncClient, w: World, name: str) -> dict[str, str]:
    """A browser-style session (bearer access token) of the person *name*."""
    resp = await client.post("/api/v1/auth/login/", json={"login": w.user(name).login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _as(
    client: AsyncClient, w: World, who: str | dict[str, str], method: str, path: str, **kw: object
) -> Response:
    if isinstance(who, dict):
        return await client.request(method, path, headers=who, **kw)  # type: ignore[arg-type]
    return await call(client, w, who, method, path, **kw)


def _hidden(resp: Response) -> None:
    for text in (SECRET, PHRASE, HIDDEN_GUEST):
        assert text not in resp.text, (text, resp.text)


def _reads(w: World, number: int) -> list[tuple[str, str, dict]]:
    """Every read route of one meeting: (method, path, request kwargs)."""
    url = f"{w.base}{number}/"
    return [
        ("GET", url, {}),
        ("GET", f"{url}links/", {}),
        ("GET", f"{url}passages/", {}),
        ("GET", f"{url}passages/", {"params": {"q": "saffron"}}),
        ("POST", f"{url}transcript/preview/", {"files": {"file": ("call.vtt", VTT, "text/vtt")}}),
    ]


# ---------------------------------------------------------------------------
# One meeting: detail, links, passages, search, preview
# ---------------------------------------------------------------------------


async def test_every_meeting_route_is_bound_by_the_person_the_agent_works_for(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _restricted(client, world, db_session)
    p_session = await _session(client, world, "member")
    q_session = await _session(client, world, "deleter")

    # The agent for the author is no participant itself, though its person may open the meeting.
    # P's own key reads with P's rights, like P's session.
    for who in (*REFUSED, "agent_for_author", "member", p_session):
        for method, path, kw in _reads(world, number):
            resp = await _as(client, world, who, method, path, **kw)
            assert resp.status_code == 404, (who, method, path, resp.text)
            _hidden(resp)

    for who in (*ALLOWED, q_session):
        detail, links, passages, search, preview = [
            await _as(client, world, who, method, path, **kw) for method, path, kw in _reads(world, number)
        ]
        for resp in (detail, links, passages, search, preview):
            assert resp.status_code == 200, (who, resp.request.url, resp.text)
        assert detail.json()["title"] == SECRET
        assert HIDDEN_GUEST in detail.text  # the participants of the meeting
        assert len(links.json()) == 1
        assert PHRASE in passages.text
        assert search.json()["total_count"] == 1 and PHRASE in search.text
        assert preview.json()["passage_count"] == 2


async def test_an_agent_writes_nothing_to_a_meeting_its_person_cannot_open(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """The writes answer like the reads: the meeting does not exist for the agent (404), not 403."""
    number = await _restricted(client, world, db_session)
    url = f"{world.base}{number}/"
    lock = (await call(client, world, "deleter", "GET", url)).json()["lock_version"]
    for method, path, body in (
        ("PATCH", url, {"lock_version": lock, "title": "Renamed"}),
        ("PUT", f"{url}participants/", {"participants": []}),
        ("POST", f"{url}links/", {"target": f"{world.project.key}-{world.issues['Linked'].sequence_number}"}),
    ):
        resp = await call(client, world, "agent", method, path, json=body)
        assert resp.status_code == 404, (method, resp.text)
        _hidden(resp)
    resp = await call(client, world, "agent", "POST", f"{url}transcript/", files={"file": ("call.vtt", VTT)})
    assert resp.status_code == 404, resp.text
    _hidden(resp)
    assert (await call(client, world, "deleter", "GET", url)).json()["title"] == SECRET
    # On a meeting both may open, the account's own permissions still answer 403 (it lacks delete_meetings).
    open_meeting = await create_meeting(client, world, title="Open sync")
    resp = await call(client, world, "agent", "DELETE", f"{world.base}{open_meeting['number']}/")
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == "permission_denied"


# ---------------------------------------------------------------------------
# The list: rows, counts, pages, the participant filter
# ---------------------------------------------------------------------------


async def test_the_list_leaves_the_meeting_out_of_rows_counts_and_pages(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await create_meeting(client, world, title="Open sync one")
    await create_meeting(client, world, title="Open sync two")
    await _restricted(client, world, db_session)
    p_session = await _session(client, world, "member")
    q_session = await _session(client, world, "deleter")

    async def pages(who: str | dict[str, str]) -> tuple[int, list[str], str]:
        titles, texts, total = [], [], 0
        for offset in range(4):
            resp = await _as(client, world, who, "GET", world.base, params={"limit": 1, "offset": offset})
            assert resp.status_code == 200, resp.text
            body = resp.json()
            total = body["total_count"]
            titles += [item["title"] for item in body["items"]]
            texts.append(resp.text)
        return total, titles, "".join(texts)

    for who in (*REFUSED, p_session):
        total, titles, text = await pages(who)
        assert total == 2 and len(titles) == 2 and SECRET not in titles, who
        assert SECRET not in text and HIDDEN_GUEST not in text
    for who in (*ALLOWED, q_session):
        total, titles, _text = await pages(who)
        assert total == 3 and SECRET in titles, who

    # Filtering by a participant must not reveal the meeting either.
    params = {"participant": world.user("participant").id}
    for who in REFUSED:
        resp = await call(client, world, who, "GET", world.base, params=params)
        assert resp.status_code == 200 and resp.json()["total_count"] == 0
        _hidden(resp)
    for who in ALLOWED:
        resp = await call(client, world, who, "GET", world.base, params=params)
        assert resp.json()["total_count"] == 1 and SECRET in resp.text


# ---------------------------------------------------------------------------
# External participants and notifications
# ---------------------------------------------------------------------------


async def test_a_guest_of_only_that_meeting_is_hidden_from_the_agent(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _restricted(client, world, db_session)
    ext = f"/api/v1/projects/{world.project.key}/external-participants/"
    found = await call(client, world, "agent_for_deleter", "GET", ext, params={"q": "orchid"})
    assert found.status_code == 200 and found.json()["total_count"] == 1
    guest_id = found.json()["items"][0]["id"]

    allowed_total = (await call(client, world, "agent_for_deleter", "GET", ext)).json()["total_count"]
    for who in REFUSED:
        for params in ({}, {"q": "orchid"}):
            resp = await call(client, world, who, "GET", ext, params=params)
            assert resp.status_code == 200
            _hidden(resp)
        listed = (await call(client, world, who, "GET", ext)).json()
        assert listed["total_count"] == allowed_total - 1
        resp = await call(client, world, who, "GET", f"{ext}{guest_id}/")
        assert resp.status_code == 404
        _hidden(resp)
    for who in ALLOWED:
        resp = await call(client, world, who, "GET", f"{ext}{guest_id}/")
        assert resp.status_code == 200 and HIDDEN_GUEST in resp.text


async def test_notifications_name_the_meeting_only_when_the_person_may_open_it(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await _restricted(client, world, db_session)
    allowed = await call(client, world, "agent_for_deleter", "GET", "/api/v1/notifications/", params={"state": "all"})
    assert allowed.status_code == 200
    assert SECRET in allowed.text  # the same row, rendered for an agent whose person may open the meeting
    refused = await call(client, world, "agent", "GET", "/api/v1/notifications/", params={"state": "all"})
    assert refused.status_code == 200
    _hidden(refused)
    # The row about the meeting is left out altogether, from the list and the counts.
    assert [item for item in refused.json()["items"] if item["kind"] == "meeting"] == []
    assert refused.json()["unread_count"] == 0


# ---------------------------------------------------------------------------
# The person's access changes during the test
# ---------------------------------------------------------------------------


async def test_the_agent_follows_its_person_joining_and_leaving_the_meeting(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _restricted(client, world, db_session)
    url = f"{world.base}{number}/"
    assert (await call(client, world, "agent", "GET", url)).status_code == 404

    async def put(names: tuple[str, ...]) -> None:
        resp = await call(
            client,
            world,
            "author",
            "PUT",
            f"{url}participants/",
            json={"participants": [*_participants(world, *names), {"external_name": HIDDEN_GUEST}]},
        )
        assert resp.status_code == 200, resp.text

    await put((*PARTICIPANTS, "member"))
    detail = await call(client, world, "agent", "GET", url)
    assert detail.status_code == 200 and detail.json()["title"] == SECRET
    passages = await call(client, world, "agent", "GET", f"{url}passages/")
    assert passages.status_code == 200 and PHRASE in passages.text
    listed = await call(client, world, "agent", "GET", world.base)
    assert listed.json()["total_count"] == 1 and SECRET in listed.text

    await put(PARTICIPANTS)
    for method, path, kw in _reads(world, number):
        resp = await call(client, world, "agent", method, path, **kw)
        assert resp.status_code == 404, (method, path, resp.text)
        _hidden(resp)
    listed = await call(client, world, "agent", "GET", world.base)
    assert listed.json()["total_count"] == 0
    _hidden(listed)


async def test_an_agent_whose_person_is_deactivated_reads_no_meeting(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """An agent working for an inactive person opens nothing, not even an open meeting: its calls are refused."""
    open_meeting = await create_meeting(client, world, title="Open sync")
    url = f"{world.base}{open_meeting['number']}/"
    assert (await call(client, world, "agent", "GET", url)).status_code == 200
    world.user("member").status = "deactivated"
    await db_session.commit()
    for path in (url, world.base):
        resp = await call(client, world, "agent", "GET", path)
        assert resp.status_code == 403 and resp.json()["errors"][0]["code"] == "on_behalf_of_inactive"
        assert "Open sync" not in resp.text
    assert (await call(client, world, "agent_for_deleter", "GET", url)).status_code == 200


async def test_a_guest_of_a_restricted_meeting_without_author_stays_locked(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """A deleted author (``author_id`` NULL) must not make the meeting's guests editable by non-participants."""
    number = await _restricted(client, world, db_session)
    await db_session.execute(
        update(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number).values(author_id=None)
    )
    await db_session.commit()
    ext = f"/api/v1/projects/{world.project.key}/external-participants/"
    guest_id = (await call(client, world, "participant", "GET", ext, params={"q": "orchid"})).json()["items"][0]["id"]
    # The manager manages meetings but is no participant; the agent's person may not manage them at all.
    for who, status in (("manager", 404), ("agent", 403)):
        resp = await call(client, world, who, "PATCH", f"{ext}{guest_id}/", json={"organisation": "Renamed Ltd"})
        assert resp.status_code == status, (who, resp.text)
        _hidden(resp)
    detail = await call(client, world, "participant", "GET", f"{ext}{guest_id}/")
    assert detail.status_code == 200 and detail.json()["organisation"] != "Renamed Ltd"
