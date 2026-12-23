"""Meeting proposals over REST: propose a batch, accept or reject, who may decide, what readers see.

Driven as non-admin users (``meeting_outcomes_world``): agents propose with
their API keys, a person decides in a browser session. Every main path checks
the answer and the stored rows.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import REDACTED_PLACEHOLDER
from specivo.conversations.schemas.transcript_review import PassageRedactIn
from specivo.models.decision import Decision
from specivo.models.issue import Issue
from specivo.models.meeting import Meeting
from specivo.models.meeting_action_item import MeetingActionItem
from specivo.models.meeting_proposal import MeetingProposal
from specivo.models.notification import Notification
from specivo.models.passage_link import PassageLink
from specivo.services import acting_principal, nameable_users, quote_copies
from specivo.services.api_key_service import ApiKeyService
from specivo.testing.browser_client import cookie_headers, open_browser_session
from tests.factories.issue import IssueFactory
from tests.integration.meeting_outcomes_world import CUES, SECRET, build_outcomes_world, meeting
from tests.integration.meeting_world import World, add_issue, call
from tests.integration.passage_link_helpers import import_transcript, vtt

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

DECISION = {
    "kind": "decision",
    "payload": {"title": "Hosted export first", "statement": "The first release ships the hosted export."},
    "passage_numbers": [2],
    "quote": "hosted export for the first release",
}
ACTION = {
    "kind": "action_item",
    "payload": {"text": "Send the export sample", "due_date": "2026-12-11"},
    "passage_numbers": [3],
}
SUMMARY = {"kind": "summary", "payload": {"text": "The team chose the hosted export."}, "passage_numbers": [2, 3]}


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_outcomes_world(db_session, "MPR")


def _path(w: World, number: int, suffix: str = "") -> str:
    return f"{w.base}{number}/proposals/{suffix}"


async def _propose(client: AsyncClient, w: World, who: str, number: int, *items: dict[str, Any]) -> Response:
    return await call(client, w, who, "POST", _path(w, number), json={"items": list(items)})


async def _browser(client: AsyncClient, db: AsyncSession, w: World, who: str, method: str, path: str, **kw: Any):
    headers = cookie_headers(await open_browser_session(db, w.user(who)))
    return await client.request(method, path, headers=headers, **kw)


async def _ids(client: AsyncClient, w: World, number: int, *items: dict[str, Any], who: str = "agent_for_author"):
    resp = await _propose(client, w, who, number, *items)
    assert resp.status_code == 200, resp.text
    return [item["id"] for item in resp.json()["items"]]


async def _count(db: AsyncSession, model: Any) -> int:
    return int(await db.scalar(select(func.count()).select_from(model)) or 0)


async def _meeting_row(db: AsyncSession, w: World, number: int) -> Meeting:
    row = await db.scalar(
        select(Meeting)
        .where(Meeting.project_id == w.project.id, Meeting.number == number)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def test_a_batch_stores_each_valid_item_drops_the_rest_and_changes_nothing_else(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    notes_stmt = select(func.count()).where(
        Notification.user_id == world.user("author").id, Notification.kind == "meeting"
    )
    notes_before = int(await db_session.scalar(notes_stmt) or 0)
    before = [await _count(db_session, m) for m in (Decision, MeetingActionItem, PassageLink)]
    hidden = await add_issue(db_session, world, "Hidden", private_by="manager")
    resp = await _propose(
        client, world, "agent_for_author", number,
        DECISION, ACTION, SUMMARY,
        {**ACTION, "passage_numbers": [99]},
        {**DECISION, "quote": "we go with the cloud export"},
        {"kind": "link", "payload": {"target": f"{world.project.key}-999"}, "passage_numbers": [4]},
        {"kind": "link", "payload": {"target": hidden.display_key}, "passage_numbers": [4]},
        {**ACTION, "payload": {"text": "Call back", "assignee": "nobody-here"}},
        {"kind": "summary", "payload": {"text": "x", "colour": "red"}, "passage_numbers": [1]},
    )  # fmt: skip
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["proposed"], body["dropped"]) == (3, 6)
    reasons = [i["reason"] for i in body["items"] if i["status"] == "dropped"]
    assert reasons == [
        "passage_not_found",
        "quote_not_in_passages",
        "target_not_found",
        "target_not_found",
        "assignee_not_found",
        "invalid",
    ]
    assert hidden.display_key not in resp.text
    after = [await _count(db_session, m) for m in (Decision, MeetingActionItem, PassageLink)]
    assert after == before
    assert (await _meeting_row(db_session, world, number)).summary is None
    stored = (await db_session.scalars(select(MeetingProposal).order_by(MeetingProposal.id))).all()
    assert [p.kind for p in stored] == ["decision", "action_item", "summary"]
    first = stored[0]
    assert first.origin == "agent" and first.status == "proposed"
    assert first.proposed_by_id == world.user("agent_for_author").id
    assert first.proposed_on_behalf_of_id == world.user("author").id
    # One notification for the batch, to the meeting's author (it has no organisers).
    assert int(await db_session.scalar(notes_stmt) or 0) == notes_before + 1


async def test_a_person_in_a_browser_accepts_and_the_record_names_the_proposer_and_the_accepter(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    decision_id, action_id = await _ids(client, world, number, DECISION, ACTION)
    resp = await _browser(client, db_session, world, "author", "POST", _path(world, number, f"{decision_id}/accept/"))
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert out["status"] == "accepted" and out["provenance"]["confirmation"] == "confirmed"
    assert out["provenance"]["by"] == world.user("agent_for_author").login
    assert out["provenance"]["on_behalf_of"] == world.user("author").login
    assert out["provenance"]["decided_by"] == world.user("author").login
    decision = await db_session.get(Decision, out["result"]["decision_id"])
    assert decision is not None and decision.title == "Hosted export first"
    assert decision.origin == "agent" and decision.created_by_id == world.user("agent_for_author").id
    assert decision.confirmed_by_id == world.user("author").id

    again = await _browser(client, db_session, world, "author", "POST", _path(world, number, f"{decision_id}/accept/"))
    assert again.status_code == 409 and again.json()["errors"][0]["code"] == "already_decided"

    edited = await _browser(
        client, db_session, world, "author", "POST", _path(world, number, f"{action_id}/accept/"),
        json={"edits": {"text": "Send the signed sample", "due_date": None},
              "create_issue": {"tracker_id": world.tracker_id}},
    )  # fmt: skip
    assert edited.status_code == 200, edited.text
    out = edited.json()
    assert out["payload"]["text"] == "Send the export sample"
    assert out["decided_payload"] == {"text": "Send the signed sample"}
    item = await db_session.get(MeetingActionItem, out["result"]["action_item_id"])
    assert item is not None and item.text == "Send the signed sample"
    issue = await db_session.get(Issue, out["result"]["issue_id"])
    assert issue is not None and issue.subject == "Send the signed sample"


async def test_an_agent_decides_only_where_the_project_allows_and_never_through_the_proposing_key(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    first, second = await _ids(client, world, number, DECISION, ACTION)
    refused = await call(client, world, "agent", "POST", _path(world, number, f"{first}/accept/"))
    assert refused.status_code == 403 and refused.json()["errors"][0]["code"] == "agent_accept_not_allowed"
    rejected = await call(client, world, "agent", "POST", _path(world, number, f"{first}/reject/"))
    assert rejected.status_code == 403

    world.project.settings = {**(world.project.settings or {}), "ai_agent_confirm": True}
    await db_session.commit()
    own = await call(client, world, "agent_for_author", "POST", _path(world, number, f"{first}/accept/"))
    assert own.status_code == 403 and own.json()["errors"][0]["code"] == "agent_accept_not_allowed"
    other = await call(client, world, "agent", "POST", _path(world, number, f"{first}/accept/"))
    assert other.status_code == 200, other.text
    assert other.json()["provenance"]["confirmation"] == "agent_confirmed"
    gone = await call(client, world, "agent_for_author", "POST", _path(world, number, f"{second}/reject/"))
    assert gone.status_code == 200 and gone.json()["status"] == "rejected"
    assert gone.json()["provenance"]["confirmation"] == "rejected"
    again = await call(client, world, "agent", "POST", _path(world, number, f"{second}/accept/"))
    assert again.status_code == 409


async def test_a_person_signed_in_cannot_propose_and_who_may_not_open_the_meeting_gets_not_found(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=True)
    person = await _browser(client, db_session, world, "author", "POST", _path(world, number), json={"items": [ACTION]})
    assert person.status_code == 403 and person.json()["errors"][0]["code"] == "proposal_needs_agent"
    for_member = await _propose(client, world, "agent", number, ACTION)
    assert for_member.status_code == 404, "agent works for member, who may not open it"
    assert SECRET not in for_member.text
    (proposal_id,) = await _ids(client, world, number, ACTION, who="author")
    for who in ("member", "outsider", "agent"):
        for method, suffix in (("GET", ""), ("POST", f"{proposal_id}/accept/"), ("POST", f"{proposal_id}/reject/")):
            resp = await call(client, world, who, method, _path(world, number, suffix))
            assert resp.status_code == 404, (who, suffix, resp.text)
            assert SECRET not in resp.text and "export sample" not in resp.text
    listed = await call(client, world, "participant", "GET", _path(world, number))
    assert listed.status_code == 200 and [p["id"] for p in listed.json()] == [proposal_id]
    assert (
        await call(client, world, "participant", "POST", _path(world, number), json={"items": [ACTION]})
    ).status_code == 403


async def test_a_meeting_holds_at_most_a_hundred_open_proposals(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    row = await _meeting_row(db_session, world, number)
    db_session.add_all(
        MeetingProposal(meeting_id=row.id, kind="summary", payload={"text": f"Draft {n}"}, passage_numbers=[1],
                        origin="agent", proposed_by_id=world.user("agent_for_author").id)
        for n in range(100)
    )  # fmt: skip
    await db_session.commit()
    resp = await _propose(client, world, "agent_for_author", number, ACTION)
    assert resp.status_code == 200, resp.text
    assert resp.json()["items"][0]["reason"] == "too_many_open_proposals"


async def _nobody(*_args: Any) -> dict[int, Any]:
    return {}


async def _other_issue(db: AsyncSession, w: World) -> Issue:
    """An issue of the world's other project, where ``member`` and ``author`` are no members."""
    issue = IssueFactory.build(
        project_id=w.other.id, project_key=w.other.key, sequence_number=1, tracker_id=w.tracker_id,
        status_id=w.status_id, priority_id=w.priority_id, author_id=w.user("scoped").id, subject="Other plan",
    )  # fmt: skip
    db.add(issue)
    await db.flush()
    issue.root_id = issue.id
    w.other.issue_sequence = 1
    await db.commit()
    return issue


async def test_a_reader_sees_no_hidden_link_target_and_no_assignee_they_may_not_list(
    client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = await meeting(client, world, restricted=False)
    row = await _meeting_row(db_session, world, number)
    hidden = await _other_issue(db_session, world)
    visible = await add_issue(db_session, world, "Open plan")
    common = {"meeting_id": row.id, "origin": "agent", "proposed_by_id": world.user("agent_for_author").id}
    db_session.add_all([
        MeetingProposal(kind="link", payload={"target": hidden.display_key, "link_type": "discussed"},
                        passage_numbers=[4], **common),
        MeetingProposal(kind="action_item", passage_numbers=[3], **common,
                        payload={"text": "Ask the vendor", "assignee": world.user("outsider").login}),
    ])  # fmt: skip
    await db_session.commit()
    (edited,) = await _ids(
        client, world, number, {"kind": "link", "payload": {"target": visible.display_key}, "passage_numbers": [4]}
    )
    # The directory is open in this world: the reader may list nobody here, as with a closed directory.
    monkeypatch.setattr(nameable_users, "listable_by_viewers", _nobody)
    shown = await call(client, world, "member", "GET", _path(world, number))
    assert shown.status_code == 200, shown.text
    assert hidden.display_key not in shown.text and world.user("outsider").login not in shown.text
    kinds = {p["kind"]: p for p in shown.json()}
    assert set(kinds) == {"action_item", "link"} and kinds["action_item"]["payload"]["assignee"] == "a person"
    monkeypatch.undo()
    # An edit to a target the accepter may not see is refused, and the proposal stays open.
    resp = await _browser(
        client, db_session, world, "author", "POST", _path(world, number, f"{edited}/accept/"),
        json={"edits": {"target": hidden.display_key}},
    )  # fmt: skip
    assert resp.status_code == 422, resp.text
    assert (await db_session.get(MeetingProposal, edited, populate_existing=True)).status == "proposed"


async def _redact(db: AsyncSession, w: World, number: int, passage: int) -> Any:
    row = await _meeting_row(db, w, number)
    with acting_principal.signed_in(w.user("author").id):
        return await quote_copies.redact(db, row, passage, PassageRedactIn(), w.user("author"))


async def test_a_redaction_clears_the_proposals_citing_the_passage_and_names_what_their_accept_made(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    summary_id, action_id, other_id = await _ids(
        client, world, number, SUMMARY, ACTION, {**DECISION, "passage_numbers": [4], "quote": "SSO rollout"}
    )
    for proposal_id in (summary_id, action_id):
        resp = await _browser(
            client, db_session, world, "author", "POST", _path(world, number, f"{proposal_id}/accept/")
        )
        assert resp.status_code == 200, resp.text
    item_id = resp.json()["result"]["action_item_id"]
    out = await _redact(db_session, world, number, 3)
    assert out.proposals_cleared == 2
    assert out.proposal_results == ["summary", f"action_item:{item_id}"]
    assert (await _meeting_row(db_session, world, number)).summary == REDACTED_PLACEHOLDER
    listed = (await call(client, world, "author", "GET", _path(world, number))).json()
    by_id = {p["id"]: p for p in listed}
    assert by_id[summary_id]["payload"]["text"] == REDACTED_PLACEHOLDER and by_id[summary_id]["redacted"]
    assert by_id[action_id]["payload"]["text"] == REDACTED_PLACEHOLDER
    assert by_id[other_id]["quote"] == "SSO rollout" and not by_id[other_id]["redacted"]
    stored = await db_session.get(MeetingProposal, action_id, populate_existing=True)
    assert stored is not None and stored.payload["text"] == REDACTED_PLACEHOLDER


async def test_after_an_import_a_proposal_counts_for_any_redaction_of_the_meeting(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    (proposal_id,) = await _ids(client, world, number, {**DECISION, "passage_numbers": [4], "quote": "SSO rollout"})
    resp = await import_transcript(client, world, number, *CUES, mode="append")
    assert resp.status_code == 201, resp.text
    stored = await db_session.get(MeetingProposal, proposal_id, populate_existing=True)
    assert stored is not None and stored.numbers_unknown
    await _redact(db_session, world, number, 1)
    listed = (await call(client, world, "author", "GET", _path(world, number))).json()
    assert listed[0]["redacted"] and listed[0]["quote"] is None
    assert "SSO rollout" not in str(listed)


async def test_an_agent_may_not_accept_its_own_proposal_through_a_second_key_of_its_account(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    (proposal_id,) = await _ids(client, world, number, DECISION)
    world.project.settings = {**(world.project.settings or {}), "ai_agent_confirm": True}
    agent = world.user("agent_for_author")
    _key, raw = await ApiKeyService().create_key(db_session, agent.id, "mpr-second", check_scope_access=False)
    await db_session.commit()
    resp = await client.post(_path(world, number, f"{proposal_id}/accept/"), headers={"Authorization": f"Bearer {raw}"})
    assert resp.status_code == 403 and resp.json()["errors"][0]["code"] == "agent_accept_not_allowed"


async def test_an_accept_is_refused_once_the_transcript_moved_or_a_cited_passage_was_redacted(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    stale_id, redacted_id = await _ids(client, world, number, {**ACTION, "passage_numbers": [4]}, DECISION)
    await _redact(db_session, world, number, 2)
    resp = await _browser(client, db_session, world, "author", "POST", _path(world, number, f"{redacted_id}/accept/"))
    assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "proposal_redacted"
    # Citing a redacted passage now is dropped; its words do not travel in a proposal.
    dropped = await _propose(client, world, "agent_for_author", number, {**SUMMARY, "passage_numbers": [2]})
    assert dropped.json()["items"][0]["reason"] == "passage_redacted"
    # Only the instance administrator in a browser may import over a redaction.
    files = {"file": ("call.vtt", vtt(("Alex Kim", "One more thing.")), "text/vtt")}
    data = {"mode": "append", "force_redactions": "true"}
    imported = await _browser(
        client, db_session, world, "admin", "POST", f"{world.base}{number}/transcript/", files=files, data=data
    )
    assert imported.status_code == 201, imported.text
    resp = await _browser(client, db_session, world, "author", "POST", _path(world, number, f"{stale_id}/accept/"))
    assert resp.status_code == 409 and resp.json()["errors"][0]["code"] in ("proposal_stale", "proposal_redacted")
    rejected = await _browser(client, db_session, world, "author", "POST", _path(world, number, f"{stale_id}/reject/"))
    assert rejected.status_code == 200 and rejected.json()["numbers_unknown"]


async def test_a_quote_runs_across_passages_only_where_they_follow_each_other(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    across = {**SUMMARY, "quote": "first release. Send the export"}
    gap = {**SUMMARY, "passage_numbers": [2, 4], "quote": "first release. The SSO rollout"}
    resp = await _propose(client, world, "agent_for_author", number, across, gap)
    assert [i["status"] for i in resp.json()["items"]] == ["proposed", "dropped"], resp.text
    assert resp.json()["items"][1]["reason"] == "quote_not_in_passages"


async def test_a_redaction_anywhere_clears_every_summary_proposal_made_before_it(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    number = await meeting(client, world, restricted=False)
    (before,) = await _ids(client, world, number, {**SUMMARY, "passage_numbers": [1]})
    out = await _redact(db_session, world, number, 4)
    assert out.proposals_cleared == 1
    (after,) = await _ids(client, world, number, {**SUMMARY, "passage_numbers": [1]})
    listed = {p["id"]: p for p in (await call(client, world, "author", "GET", _path(world, number))).json()}
    assert listed[before]["payload"]["text"] == REDACTED_PLACEHOLDER
    assert listed[after]["payload"]["text"] == SUMMARY["payload"]["text"] and not listed[after]["redacted"]
    accepted = await _browser(client, db_session, world, "author", "POST", _path(world, number, f"{after}/accept/"))
    assert accepted.status_code == 200, accepted.text
