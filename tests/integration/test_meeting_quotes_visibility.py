"""Quotes of a meeting on a linked issue reach only readers who may open the meeting; agents are bound by their person.

The quote endpoint is where a restricted meeting could leak: its readers are
the issue's readers. Each "absent" assertion checks the response body for the
passage text, the meeting title and the speaker's name, and is paired with the
same call returning the quote for a reader who may open the meeting.

Readers, all non-admin, all able to see the linked issue (in project ``B``):

- ``participant``: a participant of the restricted meeting;
- ``member``: a member of the meeting's project (with ``view_meetings``), not a participant;
- ``outsider_b``: a member of project ``B`` only;
- ``issues_only``: a member of the meeting's project without ``view_meetings``.

Agents: a person's own key; ``agent`` (a participant working for ``member``,
who is not one); ``agent_for_deleter`` (a participant working for a
participant); ``autonomous`` (a participant working for nobody).
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.issue import Issue
from specivo.models.passage_link import PassageLink
from specivo.models.role import Role
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting, join
from tests.integration.passage_link_helpers import import_transcript, issue_quotes_path, link

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SECRET = "Harbour acquisition briefing"
PHRASE = "The Saffron lighthouse terms close on Monday."
SPEAKER = "Nok Sriwan"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "PLV")
    viewer = (await db_session.execute(select(Role).where(Role.name == "PLV Viewer"))).scalar_one()
    editor = (await db_session.execute(select(Role).where(Role.name == "PLV Editor"))).scalar_one()
    outsider = UserFactory.build(login="plv_outsider_b", display_name="PLV outsider b", status="active")
    autonomous = ServiceAccountFactory.build(login="plv_autonomous", display_name="PLV autonomous", status="active")
    db_session.add_all([outsider, autonomous])
    await db_session.flush()
    w.users["outsider_b"], w.users["autonomous"] = outsider, autonomous
    await join(db_session, autonomous, w.project, editor)
    # Everyone who reads quotes here sees the issue in project B.
    for name in ("participant", "member", "issues_only", "outsider_b"):
        await join(db_session, w.user(name), w.other, viewer)
    await join(db_session, w.user("author"), w.other, editor)
    for name in ("outsider_b", "autonomous"):
        _key, raw = await ApiKeyService().create_key(
            db_session, w.user(name).id, f"plv-{name}", scopes=None, check_scope_access=False
        )
        w.keys[name] = raw
    await db_session.commit()
    clear_role_cache(db_session)
    return w


async def _issue_in_b(db: AsyncSession, w: World) -> str:
    issue = IssueFactory.build(
        project_id=w.other.id,
        project_key=w.other.key,
        sequence_number=1,
        tracker_id=w.tracker_id,
        status_id=w.status_id,
        priority_id=w.priority_id,
        author_id=w.user("author").id,
        subject="Harbour follow-up",
    )
    db.add(issue)
    await db.flush()
    issue.root_id = issue.id
    w.other.issue_sequence = 1
    await db.commit()
    return f"{w.other.key}-1"


async def _meeting(client: AsyncClient, w: World, visibility: str, participants: tuple[str, ...]) -> int:
    meeting = await create_meeting(
        client,
        w,
        title=SECRET,
        visibility=visibility,
        participants=[{"user_id": w.user(n).id} for n in participants],
    )
    number = int(meeting["number"])
    resp = await import_transcript(client, w, number, (SPEAKER, PHRASE), ("Alex Kim", "Noted."))
    assert resp.status_code == 201, resp.text
    return number


async def _quotes(client: AsyncClient, w: World, who: str, ref: str) -> Response:
    resp = await call(client, w, who, "GET", issue_quotes_path(ref))
    assert resp.status_code == 200, (who, resp.text)
    return resp


def _shows(resp: Response) -> None:
    body = resp.json()
    assert body["total_count"] == 1 and len(body["items"]) == 1, body
    quote = body["items"][0]
    assert (quote["text"], quote["meeting_title"], quote["speaker"]) == (PHRASE, SECRET, SPEAKER)


def _hides(resp: Response) -> None:
    body = resp.json()
    assert body["items"] == [] and body["total_count"] == 0, body
    for text in (PHRASE, SECRET, SPEAKER, "Saffron", "meeting:"):
        assert text not in resp.text, (text, resp.text)


async def test_a_restricted_meetings_quote_reaches_only_its_participants(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    ref = await _issue_in_b(db_session, world)
    number = await _meeting(client, world, "participants", ("participant", "author"))
    resp = await link(client, world, "author", number, 1, ref)
    assert resp.status_code == 201, resp.text

    _shows(await _quotes(client, world, "participant", ref))
    for who in ("member", "outsider_b"):
        # They see the issue itself...
        assert (await call(client, world, who, "GET", f"/api/v1/issues/{ref}/")).status_code == 200
        # ...and nothing of the meeting.
        _hides(await _quotes(client, world, who, ref))
    # Not even the meeting's own link list or passages.
    for who in ("member", "outsider_b"):
        resp = await call(client, world, who, "GET", f"{world.base}{number}/passage-links/")
        assert resp.status_code == 404 and PHRASE not in resp.text


async def test_an_open_meetings_quote_needs_view_meetings(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    ref = await _issue_in_b(db_session, world)
    number = await _meeting(client, world, "project", ())
    assert (await link(client, world, "author", number, 1, ref)).status_code == 201
    for who in ("participant", "member"):
        _shows(await _quotes(client, world, who, ref))
    for who in ("issues_only", "outsider_b"):
        assert (await call(client, world, who, "GET", f"/api/v1/issues/{ref}/")).status_code == 200
        _hides(await _quotes(client, world, who, ref))


async def test_quotes_of_an_item_the_reader_may_not_see_are_404(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    ref = await _issue_in_b(db_session, world)
    number = await _meeting(client, world, "project", ())
    assert (await link(client, world, "author", number, 1, ref)).status_code == 201
    # ``outsider`` is a member of no project.
    resp = await call(client, world, "outsider", "GET", issue_quotes_path(ref))
    assert resp.status_code == 404 and PHRASE not in resp.text
    page = await call(client, world, "member", "GET", f"/api/v1/projects/{world.project.key}/wiki/none/meeting-quotes/")
    assert page.status_code == 404


async def test_agents_link_and_quote_only_what_their_person_may(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    issue = await add_issue(db_session, world, "Agent target")
    ref = f"{world.project.key}-{issue.sequence_number}"
    participants = ("participant", "author", "deleter", "agent", "agent_for_deleter", "autonomous")
    number = await _meeting(client, world, "participants", participants)

    # A person's own key: "linked by agent on behalf of" that person.
    own = await link(client, world, "author", number, 1, ref)
    assert own.status_code == 201, own.text
    provenance = own.json()["provenance"]
    assert (provenance["origin"], provenance["acting"], provenance["via_api_key"]) == ("agent", "on_behalf_of", True)
    assert provenance["on_behalf_of"]["login"] == world.user("author").login

    # A participant service account working for a person who is not one: the meeting does not exist for it.
    refused = await link(client, world, "agent", number, 2, ref)
    assert refused.status_code == 404 and PHRASE not in refused.text
    made = await call(
        client, world, "agent", "POST", f"{world.base}{number}/excerpt-issue/",
        json={"subject": "Probe", "tracker_id": world.tracker_id, "parts": [{"from": 2}]},
    )  # fmt: skip
    assert made.status_code == 404
    _hides(await _quotes(client, world, "agent", ref))
    assert await db_session.scalar(select(func.count()).select_from(PassageLink)) == 1
    assert await db_session.scalar(select(func.count()).select_from(Issue).where(Issue.subject == "Probe")) == 0

    # Working for a participant: allowed, recorded on behalf of that person.
    allowed = await link(client, world, "agent_for_deleter", number, 2, ref)
    assert allowed.status_code == 201, allowed.text
    provenance = allowed.json()["provenance"]
    assert provenance["acting"] == "on_behalf_of"
    assert provenance["created_by"]["login"] == world.user("agent_for_deleter").login
    assert provenance["on_behalf_of"]["login"] == world.user("deleter").login
    for who in ("agent_for_deleter", "participant"):
        body = (await _quotes(client, world, who, ref)).json()
        assert body["total_count"] == 2 and PHRASE in [q["text"] for q in body["items"]], who

    # Working for nobody: its own rights decide, and the link says it acted autonomously.
    autonomous = await link(client, world, "autonomous", number, 2, ref, link_type="action_for")
    assert autonomous.status_code == 201, autonomous.text
    provenance = autonomous.json()["provenance"]
    assert (provenance["acting"], provenance["on_behalf_of"]) == ("autonomous", None)
    assert (await _quotes(client, world, "autonomous", ref)).json()["total_count"] == 3

    # The non-participant person's agent still sees no quote, and the person neither.
    for who in ("agent", "member"):
        _hides(await _quotes(client, world, who, ref))
