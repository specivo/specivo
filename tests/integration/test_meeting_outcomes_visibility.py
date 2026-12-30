"""Who sees meeting outcomes beyond the meeting: glossary mentions in passages, the knowledge report, the series agenda.

Readers, all non-admin: ``participant`` (of the restricted meeting),
``member`` (of the project, not a participant), ``outsider`` (of no project).
Each "absent" check looks for the meeting title and the passage text in the
body, next to the same call showing them to the participant. Glossary
mentions come from the real matcher, run as the rule task runs it after an
import (``RuleRuns``).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.concept import ConceptMention, ConceptTerm, EntityConcept
from specivo.models.meeting import Meeting
from specivo.models.meeting_action_item import MeetingActionItem
from specivo.models.provenance import ORIGIN_RULE
from specivo.services.glossary_passages import match_meeting
from tests.factories.lookups import StatusFactory
from tests.integration.meeting_outcomes_world import (
    SECRET,
    add_item,
    build_outcomes_world,
    curated_concept,
    items_path,
    meeting,
)
from tests.integration.meeting_world import World, call
from tests.integration.passage_link_helpers import RuleRuns

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SLIPPED = "The SSO rollout slipped by a week."
THAI = "ระบบชำระเงิน"
THAI_CUES = (
    ("Alex Kim", "Good morning, everyone."),
    ("Nok Sriwan", f"เราต้องทดสอบ{THAI}ก่อนวันศุกร์"),
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_outcomes_world(db_session, "MOV")


@pytest.fixture
def rules(monkeypatch: pytest.MonkeyPatch) -> RuleRuns:
    return RuleRuns(monkeypatch)


def _hidden(resp: Response, *phrases: str) -> None:
    for phrase in (SECRET, SLIPPED, *phrases):
        assert phrase not in resp.text, (phrase, resp.text)


def _glossary(world: World) -> str:
    return f"/api/v1/projects/{world.project.key}/glossary/"


async def _concept(client: AsyncClient, world: World, who: str, concept_id: int) -> Response:
    return await call(client, world, who, "GET", f"{_glossary(world)}{concept_id}/")


async def _mentions(client: AsyncClient, world: World, who: str, concept_id: int) -> Response:
    resp = await call(client, world, who, "GET", f"{_glossary(world)}{concept_id}/mentions/")
    assert resp.status_code == 200, (who, resp.text)
    return resp


async def test_a_glossary_term_in_a_restricted_passage_counts_only_for_its_participants(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    concept = await curated_concept(client, world, "Single sign-on", "SSO")
    number = await meeting(client, world, restricted=True)
    await _run(rules, db_session)

    seen = await _mentions(client, world, "participant", concept["id"])
    assert seen.json()["total_count"] == 1, seen.text
    source = seen.json()["items"][0]["source"]
    assert source["type"] == "passage" and source["ref"] == f"meeting:{world.project.key}/{number}#p4"
    assert source["title"] == SECRET
    assert (await _concept(client, world, "participant", concept["id"])).json()["mention_count"] == 1

    # Curated: the member sees the concept, with no mention of the restricted meeting.
    member = await _concept(client, world, "member", concept["id"])
    assert member.status_code == 200 and member.json()["mention_count"] == 0
    hidden = await _mentions(client, world, "member", concept["id"])
    assert hidden.json()["total_count"] == 0
    _hidden(hidden)
    _hidden(member)
    assert (await _concept(client, world, "outsider", concept["id"])).status_code == 404


async def _run(rules: RuleRuns, db: AsyncSession) -> None:
    """Run the rule the import queued, as its task does after the commit."""
    assert rules.runs, "the import queues the rule"
    await rules.run(db)


async def test_an_extracted_concept_seen_only_in_a_restricted_meeting_is_hidden_from_others(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    world.project.settings = {**(world.project.settings or {}), "concept_extraction": True}
    number = await meeting(client, world, restricted=True)
    meeting_row = await db_session.scalar(
        select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number)
    )
    assert meeting_row is not None
    concept = EntityConcept(
        project_id=world.project.id, name="Harbour index", normalized="harbour index", kind="feature"
    )
    db_session.add(concept)
    await db_session.flush()
    db_session.add(
        ConceptTerm(
            concept_id=concept.id,
            project_id=world.project.id,
            term="Harbour index",
            normalized="harbour index",
            is_primary=True,
        )
    )
    from specivo.conversations import api as conversations

    passage = await conversations.passage_by_number(
        db_session, meeting_row.conversation_id, conversations.KIND_MEETING, 4
    )
    assert passage is not None
    db_session.add(
        ConceptMention(
            concept_id=concept.id,
            source_meeting_id=meeting_row.id,
            source_passage_id=passage.id,
            confidence=1.0,
            passage="The Harbour index slipped",
            span_start=4,
            span_end=17,
            origin=ORIGIN_RULE,
        )
    )
    await db_session.commit()

    assert (await _concept(client, world, "participant", concept.id)).json()["mention_count"] == 1
    assert (await _concept(client, world, "member", concept.id)).status_code == 404
    listed = await call(client, world, "member", "GET", _glossary(world))
    assert listed.status_code == 200 and "Harbour index" not in listed.text
    shown = await call(client, world, "participant", "GET", _glossary(world))
    assert "Harbour index" in shown.text


async def test_the_matcher_finds_a_thai_term_in_a_passage_and_forgets_it_when_the_passage_goes(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    concept = await curated_concept(client, world, "Payment system", THAI)
    number = await meeting(client, world, restricted=False, cues=THAI_CUES)
    await _run(rules, db_session)
    seen = await _mentions(client, world, "member", concept["id"])
    assert [m["source"]["ref"] for m in seen.json()["items"]] == [f"meeting:{world.project.key}/{number}#p2"]

    meeting_row = await db_session.scalar(
        select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number)
    )
    assert meeting_row is not None
    again = await match_meeting(db_session, meeting_row)
    await db_session.commit()
    assert (again.inserted, again.updated, again.deleted) == (0, 0, 0), "matching again changes nothing"

    resp = await call(client, world, "author", "DELETE", f"{world.base}{number}/passages/2/")
    assert resp.status_code == 204, resp.text
    assert (await _mentions(client, world, "member", concept["id"])).json()["total_count"] == 0


async def _report(client: AsyncClient, world: World, who: str) -> Response:
    resp = await call(
        client,
        world,
        who,
        "GET",
        f"/api/v1/projects/{world.project.key}/knowledge-report/",
        params={"rules": "action_item_without_issue"},
    )
    assert resp.status_code == 200, (who, resp.text)
    return resp


async def _age(db: AsyncSession, item_id: int, days: float) -> None:
    await db.execute(
        update(MeetingActionItem)
        .where(MeetingActionItem.id == item_id)
        .values(created_at=datetime.now(UTC) - timedelta(days=days))
    )
    await db.commit()


async def test_an_old_open_action_item_without_issue_is_a_finding_for_who_may_open_the_meeting(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting(client, world, restricted=True)
    old = (await add_item(client, world, "author", number, text="Brief the harbour board")).json()
    young = (await add_item(client, world, "author", number, text="Book the review room")).json()
    await _age(db_session, old["id"], 4)
    await _age(db_session, young["id"], 2)

    seen = await _report(client, world, "participant")
    body = seen.json()
    assert body["totals"]["action_item_without_issue"] == 1
    [finding] = body["items"]
    assert finding["rule"] == "action_item_without_issue" and finding["subject_type"] == "action_item"
    assert finding["subject_ref"] == f"action_item:{world.project.key}/{old['id']}"
    assert finding["title"] == "Brief the harbour board"

    member = await _report(client, world, "member")
    assert member.json()["totals"].get("action_item_without_issue", 0) == 0 and member.json()["items"] == []
    _hidden(member, "harbour board")
    dismiss = await call(
        client,
        world,
        "member",
        "POST",
        f"/api/v1/projects/{world.project.key}/knowledge-report/dismissals/",
        json={"rule": "action_item_without_issue", "subject_ref": finding["subject_ref"]},
    )
    assert dismiss.status_code == 404, dismiss.text

    made = await call(
        client,
        world,
        "author",
        "POST",
        f"{items_path(world, number)}{old['id']}/issue/",
        json={"tracker_id": world.tracker_id},
    )
    assert made.status_code == 201, made.text
    assert (await _report(client, world, "participant")).json()["items"] == []

    await _age(db_session, young["id"], 5)
    assert len((await _report(client, world, "participant")).json()["items"]) == 1
    dropped = await call(
        client, world, "author", "PATCH", f"{items_path(world, number)}{young['id']}/", json={"status": "dropped"}
    )
    assert dropped.status_code == 200
    assert (await _report(client, world, "participant")).json()["items"] == []


async def test_a_finding_is_dismissed_by_who_manages_meetings(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting(client, world, restricted=False)
    item = (await add_item(client, world, "author", number)).json()
    await _age(db_session, item["id"], 4)
    ref = f"action_item:{world.project.key}/{item['id']}"
    path = f"/api/v1/projects/{world.project.key}/knowledge-report/dismissals/"
    body = {"rule": "action_item_without_issue", "subject_ref": ref}
    assert (await call(client, world, "participant", "POST", path, json=body)).status_code == 403
    assert (await call(client, world, "author", "POST", path, json=body)).status_code == 201
    report = (await _report(client, world, "member")).json()
    assert report["items"] == [] and report["dismissed"]["action_item_without_issue"] == 1


async def test_the_series_agenda_lists_open_items_of_earlier_meetings_for_a_non_admin_reader(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    series = await call(
        client,
        world,
        "manager",
        "POST",
        f"/api/v1/projects/{world.project.key}/meeting-series/",
        json={
            "name": "Weekly planning",
            "dtstart": "2026-11-30T10:00:00",
            "timezone": "Asia/Bangkok",
            "recurrence": {"freq": "weekly", "byday": ["MO"]},
            "topics": [],
        },
    )
    assert series.status_code == 201, series.text
    occurrences = f"/api/v1/projects/{world.project.key}/meeting-series/{series.json()['id']}/occurrences/"
    first = await call(client, world, "manager", "POST", occurrences, json={"occurrence_at": "2026-11-30T03:00:00Z"})
    assert first.status_code in (200, 201), first.text
    number = first.json()["number"]
    open_item = (await add_item(client, world, "author", number)).json()
    tracked = (await add_item(client, world, "author", number, text="Renew the partner contract")).json()
    gone = (await add_item(client, world, "author", number, text="Order the banners")).json()
    await call(
        client, world, "author", "PATCH", f"{items_path(world, number)}{gone['id']}/", json={"status": "dropped"}
    )
    made = await call(
        client,
        world,
        "author",
        "POST",
        f"{items_path(world, number)}{tracked['id']}/issue/",
        json={"tracker_id": world.tracker_id},
    )
    assert made.status_code == 201, made.text

    agenda_path = f"/api/v1/projects/{world.project.key}/meeting-series/{series.json()['id']}/agenda/"
    agenda = await call(
        client, world, "participant", "GET", agenda_path, params={"occurrence_at": "2026-12-07T03:00:00Z"}
    )
    assert agenda.status_code == 200, agenda.text
    items = {item["id"]: item for item in agenda.json()["action_items"]}
    assert set(items) == {open_item["id"], tracked["id"]}
    assert items[tracked["id"]]["issue_ref"] == made.json()["issue_ref"] and items[open_item["id"]]["issue_ref"] is None

    closed = StatusFactory.build(name="MOV Closed", position=9, category="closed")
    db_session.add(closed)
    await db_session.commit()
    issue = await call(client, world, "admin", "GET", f"/api/v1/issues/{made.json()['issue_ref']}/")
    resp = await call(
        client,
        world,
        "admin",
        "PATCH",
        f"/api/v1/issues/{made.json()['issue_ref']}/",
        json={"status_id": closed.id, "lock_version": issue.json()["lock_version"]},
    )
    assert resp.status_code == 200, resp.text
    agenda = await call(
        client, world, "participant", "GET", agenda_path, params={"occurrence_at": "2026-12-07T03:00:00Z"}
    )
    assert [item["id"] for item in agenda.json()["action_items"]] == [open_item["id"]]


async def test_a_glossary_rematch_after_a_redaction_keeps_no_excerpt_of_the_hidden_words(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    from specivo.services.glossary_rematch import rematch_project
    from tests.integration.passage_link_helpers import passages, session_headers

    concept = await curated_concept(client, world, "Rollout plan", "rollout")
    number = await meeting(client, world, restricted=True)
    await _run(rules, db_session)
    assert (await _mentions(client, world, "participant", concept["id"])).json()["total_count"] == 1

    start = SLIPPED.index("rollout")
    resp = await client.post(
        f"{world.base}{number}/passages/4/redact/",
        json={
            "start": start,
            "end": start + len("rollout"),
            "lock_version": (await passages(client, world, number))[4]["lock_version"],
        },
        headers=await session_headers(client, world, "author"),
    )
    assert resp.status_code in (200, 201), resp.text
    await rematch_project(db_session, world.project.id)
    excerpts = list(
        await db_session.scalars(select(ConceptMention.passage).where(ConceptMention.source_passage_id.is_not(None)))
    )
    assert not any("rollout" in (text or "") for text in excerpts), excerpts
    assert (await _mentions(client, world, "participant", concept["id"])).json()["total_count"] == 0


async def test_a_rematch_keeps_a_restricted_passage_mention_hidden_from_others(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    from specivo.services.glossary_rematch import rematch_project

    number = await meeting(client, world, restricted=True)
    concept = await curated_concept(client, world, "Single sign-on", "SSO")
    await rematch_project(db_session, world.project.id)
    seen = await _mentions(client, world, "participant", concept["id"])
    assert [m["source"]["ref"] for m in seen.json()["items"]] == [f"meeting:{world.project.key}/{number}#p4"]
    member = await _concept(client, world, "member", concept["id"])
    assert member.json()["mention_count"] == 0
    _hidden(await _mentions(client, world, "member", concept["id"]))


async def test_a_mention_in_a_passage_takes_no_review(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """The audit row of a link review names the edge by id only, so nothing could hide one about a meeting."""
    from specivo.core.exceptions import NotFoundError
    from specivo.services import link_review
    from specivo.services.glossary_rematch import rematch_project

    await meeting(client, world, restricted=False)
    await curated_concept(client, world, "Single sign-on", "SSO")
    await rematch_project(db_session, world.project.id)
    mention_id = await db_session.scalar(select(ConceptMention.id).where(ConceptMention.source_passage_id.is_not(None)))
    assert mention_id is not None
    for op in link_review.REVIEW_OPS:
        with pytest.raises(NotFoundError):
            await link_review.review(db_session, world.user("admin"), op, f"mention:{mention_id}")
