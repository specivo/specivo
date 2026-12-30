"""Erasing a person when something gets in the way: other requests, the clean-up, merges, recordings, old copies."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from specivo.conversations.models.identity import ChatIdentity
from specivo.conversations.models.passage import Passage
from specivo.conversations.services import erasure, transcript_redaction
from specivo.models.concept import ConceptMention, EntityConcept
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.meeting import ExternalParticipant, Meeting, MeetingParticipant
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.speech_job import SpeechJob
from specivo.models.webhook import Webhook, WebhookDelivery
from specivo.services import conversation_erasure, erased_copies
from specivo.testing.no_ai import AiGuard
from tests.fixtures.speech_service import FakeSpeechService
from tests.fixtures.speech_service import fake_speech as fake_speech  # the fixture, re-exported for pytest
from tests.integration.browser_session import browser_headers
from tests.integration.conversation_search_world import meeting_row, meeting_with
from tests.integration.erasure_world import account, admin_headers, confirm, erase, preview, report, tables_holding
from tests.integration.ingest_world import SOURCES, conversation_of, message, sent
from tests.integration.meeting_world import World, call, create_meeting, forget_audit_throttle
from tests.integration.request_world import act, build_request_world, one_request, with_staff
from tests.integration.speech_jobs_world import (
    connect,
    ended,
    meeting_with_recording,
    opt_in,
    sends,
    sent_job,
    submit,
    submit_in_browser,
    take,
    upload_dir,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]
__all__ = ["fake_speech", "sends", "upload_dir"]

CLIENT = "501"
MARK = "zanzibar"


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_request_world(db_session, "ERE")


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    return await with_staff(client, db_session, world)


async def _started(client: AsyncClient, world: World, **body: object) -> int:
    request_id = (await preview(client, world, **body))["id"]
    resp = await confirm(client, world, request_id)
    assert resp.status_code == 202, resp.text
    return request_id


async def _new_message(client: AsyncClient, world: World, source: dict, external_id: str) -> tuple[str, str | None]:
    [row] = await sent(client, world, source, message(external_id, f"New {MARK} words", minute=50))
    return row["result"], row["reason"]


# ---------------------------------------------------------------------------
# Who is recorded afterwards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("by", ["user", "administrator"])
async def test_a_wish_during_the_erasure_outlives_it(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, by: str
) -> None:
    await sent(client, world, source, message("m1", "One"))
    request_id = await _started(client, world, accounts=[account(source, CLIENT)])
    url = f"{SOURCES}{source['id']}/identities/{CLIENT}/preferences/"
    if by == "user":
        told = await call(client, world, "bot", "POST", url, json={"do_not_record": True})
    else:
        told = await client.put(url, json={"do_not_record": True}, headers=await admin_headers(client, world))
    assert told.json()["do_not_record"] is True
    await conversation_erasure.run(db_session)
    assert (await report(client, world, request_id))["counts"]["blocked_accounts"] == 1
    assert await _new_message(client, world, source, "m2") == ("dropped", "erased_person")
    rows = await db_session.scalars(
        select(SecurityAuditLog.details).where(SecurityAuditLog.event_type == "chat_account_do_not_record_changed")
    )
    assert [(d["do_not_record"], d["by"]) for d in rows] == [(True, by)]


@pytest.mark.parametrize("blocks", [(False, True), (True, False)])
async def test_two_requests_about_one_account(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, blocks: tuple[bool, bool]
) -> None:
    """The one that wants the block gets it, whichever was first and whichever ends first."""
    await sent(client, world, source, message("m1", "One"))
    for block in blocks:
        await _started(client, world, accounts=[account(source, CLIENT)], block=block)
    await conversation_erasure.run(db_session)
    assert await _new_message(client, world, source, "m2") == ("dropped", "erased_person")


async def test_the_end_of_one_request_lifts_nothing_another_needs(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await sent(client, world, source, message("m1", "One"))
    first = await _started(client, world, accounts=[account(source, CLIENT)])
    second = await _started(client, world, accounts=[account(source, CLIENT)])
    while await conversation_erasure._step(db_session, first):
        await db_session.commit()
    await db_session.commit()
    statuses = [(await report(client, world, one))["status"] for one in (first, second)]
    assert statuses == ["done", "running"]
    assert await _new_message(client, world, source, "m2") == ("dropped", "erased_person")
    await conversation_erasure.run(db_session)
    assert (await report(client, world, second))["status"] == "done"
    assert (await _new_message(client, world, source, "m3"))[0] == "stored"


async def test_the_daily_clean_up_does_not_lose_the_block(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await sent(client, world, source, message("m1", "One"))
    request_id = await _started(client, world, accounts=[account(source, CLIENT)], block=True)
    # Everything but the end: no chat names the account any more, but its request still does.
    assert await conversation_erasure._step(db_session, request_id)
    assert await conversation_erasure._step(db_session, request_id)
    await db_session.commit()
    assert await erasure.forget_unseen_accounts(db_session, datetime.now(UTC) + timedelta(days=9), source["id"]) == 0
    # Even without the row the request does what it was asked to.
    await db_session.execute(ChatIdentity.__table__.delete().where(ChatIdentity.external_user_id == CLIENT))
    await db_session.commit()
    await conversation_erasure.run(db_session)
    assert (await report(client, world, request_id))["status"] == "done"
    assert await _new_message(client, world, source, "m2") == ("dropped", "erased_person")


async def test_an_administrator_lifts_the_block_of_a_failed_request(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    await sent(client, world, source, message("m1", "One"))
    request_id = await _started(client, world, accounts=[account(source, CLIENT)])
    url = f"{SOURCES}{source['id']}/identities/{CLIENT}/preferences/"
    headers = await admin_headers(client, world)
    while_running = await client.put(url, json={"do_not_record": False}, headers=headers)
    assert while_running.json()["do_not_record"] is True

    async def fails(*_args: object, **_kwargs: object) -> dict:
        raise RuntimeError

    with monkeypatch.context() as patched:
        patched.setattr(erased_copies, "replace", fails)
        for _try in range(conversation_erasure.MAX_ATTEMPTS):
            await conversation_erasure.run(db_session)
    assert (await report(client, world, request_id))["status"] == "failed"
    assert (await client.put(url, json={"do_not_record": False}, headers=headers)).json()["do_not_record"] is False
    assert (await _new_message(client, world, source, "m2"))[0] == "stored"


async def test_an_account_that_is_gone_needs_a_new_preview(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await sent(client, world, source, message("m1", "One"))
    body = await preview(client, world, accounts=[account(source, CLIENT)], block=True)
    await db_session.execute(ChatIdentity.__table__.delete().where(ChatIdentity.external_user_id == CLIENT))
    await db_session.commit()
    late = await confirm(client, world, body["id"])
    assert (late.status_code, late.json()["errors"][0]["code"]) == (409, "account_gone")


# ---------------------------------------------------------------------------
# Copies
# ---------------------------------------------------------------------------


async def test_what_repeats_the_issue_and_what_only_looks_like_it(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    said = f"The gate by the {MARK} office has been shut since Monday and nobody opened it"
    request = await one_request(client, world, source, said, "New")
    title = f"{said[:40]}…"
    made = await act(
        client,
        world,
        "author",
        request,
        "issue",
        subject=title,
        tracker_id=world.tracker_id,
        copy_quote=True,
        numbers=[1, 2],
    )
    assert made.status_code == 201, made.text
    issue_id = made.json()["issue_id"]
    comment = Journal(
        issue_id=issue_id, project_id=world.project.id, user_id=world.user("member").id, notes="New", sequence=900
    )
    concept = EntityConcept(project_id=world.project.id, name="Office", normalized="office", kind="term")
    hook = Webhook(project_id=world.project.id, url="https://hooks.example/in", secret="s", events=["issue.updated"])
    db_session.add_all([comment, concept, hook])
    await db_session.flush()
    window = f"by the {MARK} office has been"
    db_session.add(
        ConceptMention(
            concept_id=concept.id, source_issue_id=issue_id, passage=window, span_start=16, span_end=22, confidence=1.0
        )
    )
    issue = {"id": issue_id, "subject": title, "status": {"id": 1, "name": "New"}, "description": f"> {said}\n>\n> New"}
    changes = {"subject": {"old": title, "new": "Gate"}, "status": {"old": "New", "new": "Closed"}}
    data = {"issue": issue, "changes": changes, "notes": "New"}
    delivery = WebhookDelivery(webhook_id=hook.id, event="issue.updated", payload={"event": "New", "data": data})
    db_session.add(delivery)
    await db_session.commit()

    done = await erase(client, db_session, world, accounts=[account(source, CLIENT)])

    # The comment "New" may be a copy or a teammate's own word: a person has to look.
    assert done["conversations"][0]["copies"][0]["outcome"] == "check"
    assert await tables_holding(db_session, MARK) == []
    row = await db_session.get(Issue, issue_id, populate_existing=True)
    assert row is not None
    assert (row.subject, row.description) == ("[erased]", "> [erased]\n>\n> [erased]")
    await db_session.refresh(comment)
    assert comment.notes == "New"
    await db_session.refresh(delivery)
    assert delivery.payload["event"] == "New"
    left = delivery.payload["data"]
    assert left["issue"]["status"] == {"id": 1, "name": "New"} and left["notes"] == "New"
    assert left["changes"] == {"subject": {"old": "[erased]", "new": "Gate"}, "status": {"old": "New", "new": "Closed"}}
    assert left["issue"]["subject"] == "[erased]" and MARK not in left["issue"]["description"]


async def test_an_issue_that_may_still_repeat_the_words_is_to_be_checked(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    said = r"The key is in C:\Users\_shared\.ssh next to the harbour plans"
    request = await one_request(client, world, source, said, "Please tell nobody about any of it")
    made = [
        await act(
            client,
            world,
            "author",
            request,
            "issue",
            subject="Keys",
            tracker_id=world.tracker_id,
            copy_quote=True,
            numbers=[1, 2],
        )
    ]
    issue_id = made[0].json()["issue_id"]
    db_session.add(
        Journal(
            issue_id=issue_id,
            project_id=world.project.id,
            user_id=world.user("member").id,
            notes="She said: tell nobody about the key",
            sequence=900,
        )
    )
    await db_session.commit()
    done = await erase(client, db_session, world, accounts=[account(source, CLIENT)])
    assert [copy["outcome"] for copy in done["conversations"][0]["copies"]] == ["check"]
    row = await db_session.get(Issue, issue_id, populate_existing=True)
    assert row is not None and row.description == "> [erased]\n>\n> [erased]"


async def test_an_issue_made_of_a_message_deleted_before_is_listed(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    request = await one_request(client, world, source, f"The {MARK} gate has been shut since Monday")
    made = await act(
        client, world, "author", request, "issue", subject="Gate", tracker_id=world.tracker_id, copy_quote=True
    )
    await sent(client, world, source, {"type": "delete", "external_id": "q1"}, message("m2", "Another"))
    done = await erase(client, db_session, world, accounts=[account(source, CLIENT)])
    [part] = done["conversations"]
    assert part["copies"] == [
        {"kind": "issue", "id": made.json()["issue_id"], "ref": made.json()["issue_ref"], "outcome": "check"}
    ]


# ---------------------------------------------------------------------------
# Meetings
# ---------------------------------------------------------------------------


async def _attendee(db: AsyncSession, world: World, number: int) -> tuple[ExternalParticipant, Meeting]:
    """An external participant listed in the meeting, mapped to nobody who speaks there."""
    chat = await meeting_row(db, world, number)
    meeting = await db.scalar(select(Meeting).where(Meeting.conversation_id == chat.id))
    assert meeting is not None
    guest = ExternalParticipant(project_id=world.project.id, name=f"Dana {MARK}", email=f"{MARK}@client.example")
    db.add(guest)
    await db.flush()
    db.add(MeetingParticipant(meeting_id=meeting.id, external_participant_id=guest.id))
    await db.commit()
    return guest, meeting


async def test_a_meeting_that_only_lists_the_person_counts(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting_with(client, world, ("Speaker 1", "Who is this?"), ("Speaker 2", "No idea"))
    guest, meeting = await _attendee(db_session, world, number)
    hold = f"{world.base}{number}/legal-hold/"
    assert (await call(client, world, "admin", "PUT", hold)).status_code == 200
    body = await preview(client, world, external_participant_ids=[guest.id])
    [row] = body["conversations"]
    assert (row["number"], row["passages"], row["unmapped_speakers"], row["legal_hold"]) == (number, 0, 2, True)
    refused = await confirm(client, world, body["id"])
    assert (refused.status_code, refused.json()["errors"][0]["code"]) == (409, "conversation_on_hold")
    await db_session.refresh(guest)
    assert MARK in guest.name
    assert (await call(client, world, "admin", "DELETE", hold)).status_code == 200
    done = await erase(client, db_session, world, external_participant_ids=[guest.id])
    [part] = done["conversations"]
    assert (part["number"], part["counts"]) == (number, {"unmapped_speakers": 2})
    await db_session.refresh(guest)
    assert (guest.name, guest.email) == ("Erased person", None)
    assert await tables_holding(db_session, MARK) == []


@pytest.mark.parametrize(
    ("days", "changed", "allowed"),
    [
        (7, {}, True),
        # Held, and nobody has imported its transcript or uploaded its recording yet.
        (-1, {}, False),
        # Moved to a later day after it had a recording.
        (7, {"media_deleted_at": datetime(2026, 12, 1, tzinfo=UTC)}, False),
        (7, {"media_url": "https://files.example/call"}, False),
        (7, {"status": "held"}, False),
        (7, {"transcript_status": "imported"}, False),
    ],
)
async def test_only_a_meeting_still_to_come_can_be_transcribed_later(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    days: int,
    changed: dict[str, object],
    allowed: bool,
) -> None:
    starts = (datetime.now(UTC) + timedelta(days=days)).replace(tzinfo=None).isoformat()
    number = int((await create_meeting(client, world, starts_at=starts, timezone="UTC"))["number"])
    guest, meeting = await _attendee(db_session, world, number)
    for name, value in changed.items():
        setattr(meeting, name, value)
    await db_session.commit()
    await erase(client, db_session, world, external_participant_ids=[guest.id])
    chat = await meeting_row(db_session, world, number)
    assert await transcript_redaction.withholds_recording(db_session, chat.id) is not allowed
    if not changed:
        files = {"file": ("call.vtt", b"WEBVTT\n\n00:00.000 --> 00:02.000\n<v Alex Kim>Hello</v>\n", "text/vtt")}
        resp = await call(client, world, "author", "POST", f"{world.base}{number}/transcript/", files=files)
        assert resp.status_code == (201 if allowed else 403), resp.text


async def test_a_transcript_deleted_by_hand_is_not_imported_again(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    starts = (datetime.now(UTC) + timedelta(days=7)).replace(tzinfo=None).isoformat()
    number = await meeting_with(client, world, ("Speaker 1", "Who is this?"), starts_at=starts)
    guest, _meeting = await _attendee(db_session, world, number)
    gone = await call(client, world, "author", "DELETE", f"{world.base}{number}/passages/1/")
    assert gone.status_code in (200, 204), gone.text
    await erase(client, db_session, world, external_participant_ids=[guest.id])
    chat = await meeting_row(db_session, world, number)
    assert await transcript_redaction.withholds_recording(db_session, chat.id) is True


async def test_a_copy_of_words_purged_before_is_to_be_checked(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    known = "We close the account for good on Monday"
    number = await meeting_with(client, world, ("Dana", "My PIN is 7731"), ("Dana", known))
    body = {"subject": "Account", "tracker_id": world.tracker_id, "parts": [{"from": 1, "to": 2}], "copy_quote": True}
    made = await call(client, world, "manager", "POST", f"{world.base}{number}/excerpt-issue/", json=body)
    assert made.status_code == 201 and made.json()["quote_copied"] is True, made.text
    author = await browser_headers(client, world.user("author").login)
    hidden = await client.post(f"{world.base}{number}/passages/1/redact/", json={}, headers=author)
    assert hidden.status_code == 200, hidden.text
    admin = await admin_headers(client, world)
    url = f"{world.base}{number}/redactions/"
    [item] = (await client.get(url, headers=admin)).json()["items"]
    purged = await client.post(f"{url}{item['id']}/purge/", json={"confirm": True}, headers=admin)
    assert purged.status_code == 200, purged.text
    done = await _erase_speaker(client, db_session, world, number)
    outcomes = {copy["kind"]: copy["outcome"] for copy in done["conversations"][0]["copies"]}
    assert outcomes["issue"] == "check"
    issue = await db_session.get(Issue, made.json()["issue_id"], populate_existing=True)
    assert issue is not None and known not in (issue.description or "")


async def test_words_of_others_merged_into_the_persons_are_counted(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting_with(client, world, ("Dana", "The first thing"), ("Sam Lee", "The second thing"))
    guest, _meeting = await _attendee(db_session, world, number)
    url = f"{world.base}{number}/speakers/"
    listed = (await call(client, world, "author", "GET", url)).json()["items"]
    dana = next(s for s in listed if s["label"] == "Dana")
    mapped = await call(
        client, world, "author", "PATCH", f"{url}{dana['id']}/", json={"external_participant_id": guest.id}
    )
    assert mapped.status_code == 200, mapped.text
    merged = await call(
        client, world, "author", "POST", f"{world.base}{number}/passages/1/merge/", json={"force": True}
    )
    assert merged.status_code == 200, merged.text
    body = await preview(client, world, external_participant_ids=[guest.id])
    assert body["conversations"][0]["merged_in"] == 1
    done = await erase(client, db_session, world, external_participant_ids=[guest.id])
    assert done["conversations"][0]["counts"]["merged_in"] == 1


async def _erase_speaker(client: AsyncClient, db: AsyncSession, world: World, number: int) -> dict:
    guest, _meeting = await _attendee(db, world, number)
    url = f"{world.base}{number}/speakers/"
    [speaker] = (await call(client, world, "author", "GET", url)).json()["items"]
    mapped = await call(
        client, world, "author", "PATCH", f"{url}{speaker['id']}/", json={"external_participant_id": guest.id}
    )
    assert mapped.status_code == 200, mapped.text
    return await erase(client, db, world, external_participant_ids=[guest.id])


async def _texts(db: AsyncSession, world: World, number: int) -> list[str]:
    chat = await meeting_row(db, world, number)
    rows = await db.scalars(select(Passage.text).where(Passage.conversation_id == chat.id).order_by(Passage.number))
    return list(rows)


async def test_the_recording_of_erased_words_is_for_administrators_only(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world, transcript=True)
    stream = f"{world.base}{number}/media/stream/"
    assert (await call(client, world, "member", "GET", stream)).status_code == 200
    done = await _erase_speaker(client, db_session, world, number)
    assert done["conversations"][0]["has_recording"] is True
    for who in ("member", "author"):
        for url in (stream, f"{world.base}{number}/media/download/"):
            assert (await call(client, world, who, "GET", url)).status_code == 404, (who, url)
    assert (await client.get(stream, headers=await admin_headers(client, world))).status_code == 200
    for kind in ("transcribe", "convert"):
        refused = await submit_in_browser(client, world, "author", number, kind)
        assert (refused.status_code, refused.json()["errors"][0]["code"]) == (409, "redacted_meeting"), kind
    assert sends == [] and await _texts(db_session, world, number) == ["[erased]"]


async def test_a_recording_already_sent_brings_nothing_back(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    waiting = await meeting_with_recording(client, db_session, world, transcript=True)
    resp = await submit(client, world, "author", waiting, "transcribe")
    job = await sent_job(db_session, resp.json()["id"])
    assert job.service_job_id is not None
    assert await take(db_session, world, ended(fake_speech, job.service_job_id)) == "pending"
    await _erase_speaker(client, db_session, world, waiting)
    stored = await db_session.get(
        SpeechJob, job.id, populate_existing=True, options=[undefer(SpeechJob.pending_content)]
    )
    assert stored is not None and (stored.result, stored.pending_content) == ("discarded", None)
    admin = await admin_headers(client, world)
    url = f"{world.base}{waiting}/speech/jobs/{job.id}/import/"
    body = {"mode": "append", "force_links": True, "force_redactions": True}
    assert (await client.post(url, json=body, headers=admin)).status_code == 404

    late = await meeting_with_recording(client, db_session, world, transcript=True)
    resp = await submit(client, world, "author", late, "transcribe")
    job = await sent_job(db_session, resp.json()["id"])
    assert job.service_job_id is not None
    await _erase_speaker(client, db_session, world, late)
    assert await take(db_session, world, ended(fake_speech, job.service_job_id)) == "transcript_purged_redactions"
    for number in (waiting, late):
        assert await _texts(db_session, world, number) == ["[erased]"]
        for mode in ("append", "replace"):
            files = {"file": ("again.vtt", b"WEBVTT\n\n00:00.000 --> 00:02.000\n<v Alex Kim>Back</v>\n", "text/vtt")}
            data = {"mode": mode, "force_links": "true", "force_redactions": "true"}
            again = await client.post(
                f"{world.base}{number}/transcript/", params=data, data=data, files=files, headers=admin
            )
            assert (again.status_code, again.json()["errors"][0]["code"]) == (403, "transcript_purged_redactions")


async def test_a_chat_deleted_while_the_job_runs(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await sent(client, world, source, message("m1", "One"))
    request_id = await _started(client, world, accounts=[account(source, CLIENT)])
    chat = await conversation_of(db_session, source)
    assert chat is not None
    url = f"/api/v1/projects/{world.project.key}/conversations/chat/{chat.number}/"
    assert (await call(client, world, "admin", "DELETE", url)).status_code == 204
    await conversation_erasure.run(db_session)
    done = await report(client, world, request_id)
    assert (done["status"], done["conversations"]) == ("done", [])
    left = select(func.count()).select_from(ChatIdentity).where(ChatIdentity.external_user_id == CLIENT)
    assert await db_session.scalar(left) == 0
