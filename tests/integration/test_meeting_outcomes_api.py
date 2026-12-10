"""Meeting outcomes over REST: decisions from passages, action items, issues from them, agents, meeting delete.

Driven as non-admin users with API keys (``meeting_outcomes_world``). Every
"hidden" assertion checks the response body for the meeting title and the
passage text, paired with the same call showing them to a participant.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.decision import Decision
from specivo.models.issue import Issue
from specivo.models.meeting_action_item import MeetingActionItem
from tests.factories.lookups import StatusFactory
from tests.integration.meeting_outcomes_world import (
    CUES,
    SECRET,
    add_item,
    build_outcomes_world,
    items_path,
    mark_decision,
    meeting,
)
from tests.integration.meeting_world import World, call, create_meeting
from tests.integration.passage_link_helpers import code

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

DECIDED = "We go with the hosted export for the first release."


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_outcomes_world(db_session, "MOA")


def _hidden(resp: Response) -> None:
    body = resp.text
    assert SECRET not in body and DECIDED not in body, body


async def _timed_meeting(client: AsyncClient, w: World) -> int:
    """A restricted meeting whose passage 2 starts at 00:14:10."""
    number = int(
        (
            await create_meeting(
                client,
                w,
                title=SECRET,
                visibility="participants",
                participants=[{"user_id": w.user(n).id} for n in ("author", "participant", "agent")],
            )
        )["number"]
    )
    body = (
        "WEBVTT\n\n00:14:00.000 --> 00:14:10.000\n<v Alex Kim>Shall we decide the export?</v>\n\n"
        f"00:14:10.000 --> 00:14:20.000\n<v Nok Sriwan>{DECIDED}</v>\n\n"
    )
    files = {"file": ("call.vtt", body.encode(), "text/vtt")}
    resp = await call(client, w, "author", "POST", f"{w.base}{number}/transcript/", files=files)
    assert resp.status_code == 201, resp.text
    return number


async def test_a_passage_marked_as_a_decision_shows_its_source_only_to_who_may_open_the_meeting(
    client: AsyncClient, world: World
) -> None:
    number = await _timed_meeting(client, world)
    resp = await mark_decision(client, world, "author", number, 2)
    assert resp.status_code == 201, resp.text
    decision = resp.json()
    assert decision["ref"] == f"decision:{world.project.key}/1"
    source = decision["source"]
    assert source["type"] == "passage" and source["at"] == "00:14:10" and source["passage_number"] == 2
    assert source["ref"] == f"meeting:{world.project.key}/{number}#p2" and source["title"] == SECRET

    path = f"/api/v1/projects/{world.project.key}/decisions/1/"
    seen = await call(client, world, "participant", "GET", path)
    assert seen.status_code == 200 and seen.json()["source"]["at"] == "00:14:10"
    assert seen.json()["source"]["title"] == SECRET

    member = await call(client, world, "member", "GET", path)
    assert member.status_code == 200, member.text
    assert member.json()["title"] == "Hosted export first" and member.json()["source"] is None
    _hidden(member)
    listed = await call(client, world, "member", "GET", f"/api/v1/projects/{world.project.key}/decisions/")
    assert listed.status_code == 200 and listed.json()["total_count"] == 1
    _hidden(listed)
    assert (await call(client, world, "outsider", "GET", path)).status_code == 404


async def test_marking_a_decision_needs_manage_decisions_and_the_meeting(client: AsyncClient, world: World) -> None:
    restricted = await meeting(client, world, restricted=True)
    public = await meeting(client, world, restricted=False)
    assert (await mark_decision(client, world, "meeting_only", public, 2)).status_code == 403
    assert (await mark_decision(client, world, "participant", restricted, 2)).status_code == 403
    for who in ("member", "outsider"):
        resp = await mark_decision(client, world, who, restricted, 2)
        assert resp.status_code == 404, (who, resp.text)
        _hidden(resp)
    assert (await mark_decision(client, world, "author", restricted, 99)).status_code == 404
    with_source = await mark_decision(client, world, "author", public, 2, source=f"{world.project.key}-1")
    assert with_source.status_code == 422, with_source.text
    assert (await mark_decision(client, world, "member", public, 2)).status_code == 201


async def _close(client: AsyncClient, world: World, ref: str, status_id: int) -> None:
    issue = await call(client, world, "admin", "GET", f"/api/v1/issues/{ref}/")
    body = {"status_id": status_id, "lock_version": issue.json()["lock_version"]}
    resp = await call(client, world, "admin", "PATCH", f"/api/v1/issues/{ref}/", json=body)
    assert resp.status_code == 200, resp.text


async def _states(client: AsyncClient, world: World, number: int, state: str) -> list[str]:
    resp = await call(client, world, "participant", "GET", items_path(world, number), params={"state": state})
    assert resp.status_code == 200, resp.text
    return [item["text"] for item in resp.json()]


async def test_an_action_item_from_a_passage_gets_an_issue_and_reads_as_the_issue_does(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting(client, world, restricted=True)
    resp = await add_item(
        client, world, "author", number, passage_number=3, assignee_id=world.user("author").id, due_date="2026-12-18"
    )
    assert resp.status_code == 201, resp.text
    item = resp.json()
    assert item["state"] == "open" and item["passage_number"] == 3 and item["has_issue"] is False
    assert item["assignee"]["user"]["login"] == world.user("author").login and item["due_date"] == "2026-12-18"
    assert await _states(client, world, number, "open") == ["Send the export sample"]

    made = await call(
        client,
        world,
        "author",
        "POST",
        f"{items_path(world, number)}{item['id']}/issue/",
        json={"tracker_id": world.tracker_id},
    )
    assert made.status_code == 201, made.text
    ref = made.json()["issue_ref"]
    issue = await db_session.get(Issue, made.json()["issue_id"])
    assert issue is not None
    await db_session.refresh(issue)
    assert issue.subject == "Send the export sample" and issue.assigned_to_id == world.user("author").id
    assert str(issue.due_date) == "2026-12-18"
    assert made.json()["item"]["issue"]["ref"] == ref and made.json()["item"]["state"] == "open"
    assert DECIDED not in (issue.description or "")
    again = await call(
        client,
        world,
        "author",
        "POST",
        f"{items_path(world, number)}{item['id']}/issue/",
        json={"tracker_id": world.tracker_id},
    )
    assert again.status_code == 422 and code(again) == "action_item_has_issue"

    closed = StatusFactory.build(name="MOA Closed", position=9, category="closed")
    db_session.add(closed)
    await db_session.commit()
    await _close(client, world, ref, closed.id)
    assert await _states(client, world, number, "done") == ["Send the export sample"]
    assert await _states(client, world, number, "open") == []
    await _close(client, world, ref, world.status_id)
    assert await _states(client, world, number, "open") == ["Send the export sample"]

    dropped = await call(
        client, world, "author", "PATCH", f"{items_path(world, number)}{item['id']}/", json={"status": "dropped"}
    )
    assert dropped.status_code == 200 and dropped.json()["state"] == "dropped"
    assert await _states(client, world, number, "open") == []


async def test_action_item_permissions(client: AsyncClient, world: World) -> None:
    restricted = await meeting(client, world, restricted=True)
    public = await meeting(client, world, restricted=False)
    assert (await add_item(client, world, "participant", restricted)).status_code == 403
    for who in ("member", "outsider"):
        resp = await add_item(client, world, who, restricted)
        assert resp.status_code == 404, (who, resp.text)
        _hidden(resp)
        listed = await call(client, world, who, "GET", items_path(world, restricted))
        assert listed.status_code == 404
    created = await add_item(client, world, "meeting_only", public)
    assert created.status_code == 201, created.text
    item_path = f"{items_path(world, public)}{created.json()['id']}/"
    no_issue = await call(
        client, world, "meeting_only", "POST", f"{item_path}issue/", json={"tracker_id": world.tracker_id}
    )
    assert no_issue.status_code == 403, no_issue.text
    assert (await call(client, world, "participant", "DELETE", item_path)).status_code == 403
    assert (await call(client, world, "author", "GET", f"{items_path(world, restricted)}")).status_code == 200
    wrong = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{items_path(world, restricted)}{created.json()['id']}/",
        json={"text": "Moved"},
    )
    assert wrong.status_code == 404, "an item is reached only through its own meeting"
    external = await add_item(client, world, "author", public, assignee_external_id=999999)
    assert external.status_code == 422, external.text
    assert (await add_item(client, world, "author", public, passage_number=99)).status_code == 404
    assert (await call(client, world, "author", "DELETE", item_path)).status_code == 204


async def test_the_project_list_counts_only_items_of_meetings_the_reader_may_open(
    client: AsyncClient, world: World
) -> None:
    restricted = await meeting(client, world, restricted=True)
    public = await meeting(client, world, restricted=False)
    assert (await add_item(client, world, "author", restricted, text="Brief the harbour board")).status_code == 201
    assert (await add_item(client, world, "author", public)).status_code == 201
    path = f"/api/v1/projects/{world.project.key}/action-items/"
    seen = await call(client, world, "participant", "GET", path, params={"state": "open"})
    assert seen.status_code == 200 and seen.json()["total_count"] == 2
    member = await call(client, world, "member", "GET", path)
    assert member.status_code == 200 and member.json()["total_count"] == 1, member.text
    assert "harbour board" not in member.text
    _hidden(member)
    assert (await call(client, world, "outsider", "GET", path)).status_code == 404


async def test_an_agent_records_outcomes_only_where_its_person_may(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting(
        client,
        world,
        restricted=True,
        participants=[{"user_id": world.user(n).id} for n in ("author", "participant", "agent", "agent_for_author")],
    )
    for resp in (
        await mark_decision(client, world, "agent", number, 2),
        await add_item(client, world, "agent", number),
    ):
        assert resp.status_code == 404, resp.text
        _hidden(resp)
    decision = await mark_decision(client, world, "agent_for_author", number, 2)
    assert decision.status_code == 201, decision.text
    assert decision.json()["on_behalf_of"] == world.user("author").login
    item = await add_item(client, world, "agent_for_author", number, passage_number=3)
    assert item.status_code == 201, item.text
    row = await db_session.get(MeetingActionItem, item.json()["id"])
    assert row is not None
    await db_session.refresh(row)
    assert row.created_by_id == world.user("agent_for_author").id
    assert row.created_on_behalf_of_id == world.user("author").id
    stored = await db_session.scalar(select(Decision).where(Decision.project_id == world.project.id))
    assert stored is not None and stored.created_on_behalf_of_id == world.user("author").id
    assert stored.created_by_id == world.user("agent_for_author").id


async def test_deleting_the_meeting_keeps_the_decision_and_the_issue(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting(client, world, restricted=False)
    assert (await mark_decision(client, world, "author", number, 2)).status_code == 201
    item = (await add_item(client, world, "author", number, passage_number=3)).json()
    made = await call(
        client,
        world,
        "author",
        "POST",
        f"{items_path(world, number)}{item['id']}/issue/",
        json={"tracker_id": world.tracker_id},
    )
    assert made.status_code == 201, made.text
    resp = await call(client, world, "deleter", "DELETE", f"{world.base}{number}/")
    assert resp.status_code == 204, resp.text

    decision = await call(client, world, "author", "GET", f"/api/v1/projects/{world.project.key}/decisions/1/")
    assert decision.status_code == 200 and decision.json()["source"] is None
    stored = await db_session.scalar(select(Decision).where(Decision.project_id == world.project.id))
    assert stored is not None
    await db_session.refresh(stored)
    assert stored.source_meeting_id is None and stored.source_excerpt_id is None
    assert await db_session.get(Issue, made.json()["issue_id"]) is not None
    assert int(await db_session.scalar(select(func.count()).select_from(MeetingActionItem)) or 0) == 0


async def test_a_passage_deleted_from_the_transcript_leaves_the_outcomes_on_the_meeting(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting(client, world, restricted=False)
    assert (await mark_decision(client, world, "author", number, 2)).status_code == 201
    item = (await add_item(client, world, "author", number, passage_number=2)).json()
    resp = await call(client, world, "author", "DELETE", f"{world.base}{number}/passages/2/")
    assert resp.status_code in (200, 204), resp.text
    decision = (await call(client, world, "author", "GET", f"/api/v1/projects/{world.project.key}/decisions/1/")).json()
    assert (
        decision["source"]["type"] == "meeting" and decision["source"]["ref"] == f"meeting:{world.project.key}/{number}"
    )
    items = (await call(client, world, "author", "GET", items_path(world, number))).json()
    assert [(i["id"], i["passage_number"]) for i in items] == [(item["id"], None)]
    assert len(CUES) == 4


async def test_merging_passages_moves_the_outcomes_to_the_first(client: AsyncClient, world: World) -> None:
    number = await meeting(client, world, restricted=False)
    assert (await mark_decision(client, world, "author", number, 3)).status_code == 201
    item = (await add_item(client, world, "author", number, passage_number=3)).json()
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/passages/2/merge/", json={"force": True})
    assert resp.status_code == 200, resp.text
    decision = (await call(client, world, "author", "GET", f"/api/v1/projects/{world.project.key}/decisions/1/")).json()
    assert decision["source"]["type"] == "passage" and decision["source"]["passage_number"] == 2
    items = (await call(client, world, "author", "GET", items_path(world, number))).json()
    assert [(i["id"], i["passage_number"]) for i in items] == [(item["id"], 2)]


async def test_an_external_assignee_must_be_a_participant_of_this_meeting(client: AsyncClient, world: World) -> None:
    other = await create_meeting(client, world, participants=[{"external_name": "Pim Chai"}])
    external_id = next(p["external"]["id"] for p in other["participants"] if p.get("external"))
    number = await meeting(client, world, restricted=False)
    resp = await add_item(client, world, "author", number, assignee_external_id=external_id)
    assert resp.status_code == 422, resp.text
    assert resp.json()["errors"][0]["field"] == "assignee_external_id"
    ok = await add_item(client, world, "author", int(other["number"]), assignee_external_id=external_id)
    assert ok.status_code == 201, ok.text
    assert ok.json()["assignee"]["external_name"] == "Pim Chai"


async def test_an_issue_the_reader_may_not_see_neither_shows_nor_closes_the_item(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting(client, world, restricted=False)
    item = (await add_item(client, world, "author", number)).json()
    made = await call(
        client,
        world,
        "author",
        "POST",
        f"{items_path(world, number)}{item['id']}/issue/",
        json={"tracker_id": world.tracker_id, "subject": "Partner export follow-up"},
    )
    assert made.status_code == 201, made.text
    issue = await db_session.get(Issue, made.json()["issue_id"])
    assert issue is not None
    closed = StatusFactory.build(name="MOA Closed hidden", position=9, category="closed")
    db_session.add(closed)
    await db_session.flush()
    issue.is_private, issue.status_id = True, closed.id
    await db_session.commit()

    author = (await call(client, world, "author", "GET", items_path(world, number))).json()
    assert author[0]["state"] == "done" and author[0]["issue"] is not None
    hidden = await call(client, world, "participant", "GET", items_path(world, number))
    [row] = hidden.json()
    assert row["has_issue"] is True and row["issue"] is None and row["state"] == "open"
    assert "Partner export follow-up" not in hidden.text
    assert await _states(client, world, number, "open") == ["Send the export sample"]
    assert await _states(client, world, number, "done") == []


async def test_the_decisions_route_refuses_a_meeting_source_the_writer_may_not_open(
    client: AsyncClient, world: World
) -> None:
    number = await meeting(client, world, restricted=True)
    path = f"/api/v1/projects/{world.project.key}/decisions/"
    body = {
        "title": "Hosted export",
        "statement": "Hosted first.",
        "source": f"meeting:{world.project.key}/{number}#p2",
    }
    for who in ("member", "agent"):
        resp = await call(client, world, who, "POST", path, json=body)
        assert resp.status_code == 422 and code(resp) == "source_not_found", (who, resp.text)
        _hidden(resp)
    missing = await call(
        client, world, "member", "POST", path, json={**body, "source": f"meeting:{world.project.key}/99"}
    )
    assert missing.status_code == 422 and code(missing) == "source_not_found"
    made = await call(client, world, "author", "POST", path, json=body)
    assert made.status_code == 201 and made.json()["source"]["passage_number"] == 2
