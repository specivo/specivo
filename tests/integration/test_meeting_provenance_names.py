"""Meeting authors and passage/excerpt provenance on the surfaces that display them."""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.mcp.register.meetings import specivo_show_meeting
from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.role import NON_MEMBER_ROLE_NAME, Role, RoleBuiltin
from specivo.services import link_provenance, passage_link_reads
from specivo.services.entity_link_model import LinkEdge, _RawEdge
from specivo.services.excerpt_service import excerpts_out
from specivo.services.meeting_service import MeetingService
from tests.integration import mcp_meeting_world
from tests.integration.feed_helpers import fetch, make_feed
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.meeting_calendar_world import frozen_clock  # noqa: F401
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting
from tests.integration.passage_link_helpers import import_transcript, issue_quotes_path, link, session_headers

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@dataclass
class Record:
    world: World
    meeting: Meeting
    link: PassageLink
    issue_ref: str

    @property
    def path(self) -> str:
        return f"{self.world.base}{self.meeting.number}/"

    @property
    def ref(self) -> str:
        return f"meeting:{self.world.project.key}/{self.meeting.number}"


@pytest.fixture
async def record(client: AsyncClient, db_session: AsyncSession) -> Record:
    world = await build_world(db_session, "MPN")
    world.project.is_public = False
    role = await db_session.scalar(select(Role).where(Role.builtin == RoleBuiltin.NON_MEMBER))
    if role is None:
        role = Role(name=NON_MEMBER_ROLE_NAME, builtin=RoleBuiltin.NON_MEMBER, permissions=[])
        db_session.add(role)
    role.permissions = sorted({*(role.permissions or []), "view_issues", "view_meetings"})
    issue = await add_issue(db_session, world, "Rollout")
    issue_ref = f"{world.project.key}-{issue.sequence_number}"
    number = (await create_meeting(client, world))["number"]
    imported = await import_transcript(client, world, number, ("Speaker", "Review the rollout plan."))
    assert imported.status_code == 201, imported.text
    result = await link(client, world, "author", number, 1, issue_ref)
    assert result.status_code == 201, result.text
    row = await db_session.get(PassageLink, result.json()["id"])
    assert row is not None
    row.confirmed_by_id = world.user("manager").id
    row.confirmed_at = row.created_at
    await db_session.commit()
    meeting = await db_session.scalar(select(Meeting).where(Meeting.conversation_id == row.conversation_id))
    assert meeting is not None
    return Record(world, meeting, row, issue_ref)


@pytest.mark.parametrize("surface", ["meeting", "passage link", "excerpt"])
async def test_private_project_serializers_mask_names_even_after_a_read_grant(
    db_session: AsyncSession, record: Record, surface: str
) -> None:
    # Private project access normally denies the outsider. Exercise the redaction
    # at the serializer boundary using rows that have already been loaded.
    world = record.world
    reader = world.user("outsider")
    if surface == "meeting":
        [out] = await MeetingService().to_out(db_session, world.project, [record.meeting], reader)
        people = [out.author]
    elif surface == "passage link":
        shapes = await passage_link_reads.provenance_out(db_session, reader, [record.link])
        out_link = shapes[record.link.id]
        people = [out_link.created_by, out_link.confirmed_by]
    else:
        excerpts = await conversations.excerpts_by_ids(db_session, {record.link.excerpt_id})
        [out_excerpt] = await excerpts_out(db_session, reader, record.meeting.project_id, list(excerpts.values()))
        people = [out_excerpt.created_by]
    for person in people:
        assert person is not None
        assert (person.id, person.login, person.name) == (None, None, "a project member")


async def test_graph_masks_private_passage_actors_at_serialization(db_session: AsyncSession, record: Record) -> None:
    raw = _RawEdge(None, None, "discussed_in", identity=("passage_link", record.link.id))
    edge = LinkEdge(record.issue_ref, record.ref, "discussed_in", None)
    await link_provenance.fill(db_session, record.world.user("outsider"), [(raw, edge)])
    assert edge.provenance is not None
    assert edge.provenance["by"] == "a project member"
    assert edge.provenance["confirmed_by"] == "a project member"
    assert "agent" not in edge.provenance


@pytest.mark.parametrize(
    ("public", "who"), [(False, "outsider"), (False, "member"), (True, "outsider"), (True, "member")]
)
async def test_rest_and_web_show_names_only_to_the_meeting_audience(
    client: AsyncClient, db_session: AsyncSession, record: Record, public: bool, who: str
) -> None:
    world = record.world
    world.project.is_public = public
    await db_session.commit()
    author = world.user("author")
    viewable = public or who == "member"
    for path in (
        record.path,
        world.base,
        f"{record.path}passage-links/",
        f"{record.path}excerpts/",
        f"{record.path}excerpts/{record.link.excerpt_id}/",
        issue_quotes_path(record.issue_ref),
    ):
        resp = await call(client, world, who, "GET", path)
        assert resp.status_code == (200 if viewable else 404), (path, resp.text)
        assert (author.display_name in resp.text) == viewable, (path, resp.text)
        assert (author.login in resp.text) == viewable, (path, resp.text)
    graph = await call(client, world, who, "GET", "/api/v1/links/", params={"ref": record.ref})
    assert graph.status_code == (200 if viewable else 404), graph.text
    assert (author.login in graph.text) == viewable, graph.text
    headers = await session_headers(client, world, who)
    page = await client.get(f"/projects/{world.project.key}/meetings/{record.meeting.number}/", headers=headers)
    assert page.status_code == (200 if viewable else 404), page.text
    assert (author.display_name in page.text) == viewable
    quote = await client.get(f"/partials/issues/{record.issue_ref}/conversation-quotes/", headers=headers)
    assert quote.status_code == 200
    assert (author.display_name in quote.text) == viewable


@pytest.mark.usefixtures("use_test_session")
@pytest.mark.parametrize(
    ("public", "who"), [(False, "outsider"), (False, "member"), (True, "outsider"), (True, "member")]
)
async def test_mcp_meeting_author(db_session: AsyncSession, record: Record, public: bool, who: str) -> None:
    world = record.world
    world.project.is_public = public
    await db_session.commit()
    author = world.user("author").display_name
    if public or who == "member":
        result = await mcp_meeting_world.call(
            world, who, specivo_show_meeting, ref=record.ref, include=["links", "excerpts"]
        )
        assert f"Author: {author}" in result
        assert "Passage links:" in result and "Excerpts:" in result
    else:
        refusal = await mcp_meeting_world.refused(world, who, specivo_show_meeting, ref=record.ref)
        assert author not in refusal


@pytest.mark.parametrize(("public", "who"), [(False, "outsider"), (False, "member"), (True, "outsider")])
@pytest.mark.usefixtures("frozen_clock")
async def test_calendar_export_has_no_provenance_names(
    client: AsyncClient, db_session: AsyncSession, record: Record, public: bool, who: str
) -> None:
    world = record.world
    world.project.is_public = public
    await db_session.commit()
    visible = public or who == "member"
    project = world.project.key if visible else None
    _, token = await make_feed(db_session, world.user(who), project=project, kinds=["meetings"])
    response = await fetch(client, token)
    assert response.status_code == 200
    assert (record.meeting.title in response.text) == visible
    for actor in (world.user("author"), world.user("manager")):
        assert actor.display_name not in response.text
        assert actor.login not in response.text
