"""What a meeting's speech job brings back: imported passages, a pending import, a playback copy, clean-up.

A transcript for a meeting without passages is imported at once as "not
verified" passages whose text origin is ``transcription`` and whose import
row names the requester, its key and the person acted for; with passages it
waits as a pending import (preview and import need ``manage_meetings``;
visibility matrix below), dropped after seven days (explicit timestamps). A
webhook and a poll of the same end import once. After every end the job and
the source file are deleted at the service and the receipts kept. A
conversion's copy becomes the recording, keeping or deleting the original; a
requester who lost the meeting meanwhile gets nothing stored.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from specivo.conversations.models.passage import PassageRevision
from specivo.core import secret_box
from specivo.models.attachment import Attachment
from specivo.models.auth import ApiKey
from specivo.models.member import Member
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.speech_connection import SPEECH_WEBHOOK_SECRET_PURPOSE, SpeechConnection
from specivo.models.speech_job import SpeechJob
from specivo.services.permission_service import clear_role_cache
from specivo.services.speech import handoff, job_runner, job_sweep, pending_imports, playback_copy
from specivo.services.speech.polling import SpeechPollService
from specivo.testing.factories.meeting import conversation_id_of
from tests.fixtures.speech_service import FakeSpeechService
from tests.fixtures.speech_service import fake_speech as fake_speech  # the fixture, re-exported for pytest
from tests.integration.browser_session import browser_headers
from tests.integration.meeting_world import World, build_world, call, create_meeting, forget_audit_throttle
from tests.integration.speech_jobs_world import (
    connect,
    ended,
    meeting_of,
    meeting_with_recording,
    opt_in,
    passages_of,
    sends,
    sent_job,
    settle,
    submit,
    submit_in_browser,
    take,
    upload_dir,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]
__all__ = ["fake_speech", "sends", "upload_dir"]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MSR")


async def _started(
    client: AsyncClient,
    db: AsyncSession,
    world: World,
    *,
    kind: str = "transcribe",
    who: str = "author",
    transcript: bool = False,
    participants: tuple[str, ...] | None = None,
    **settings: Any,
) -> tuple[int, SpeechJob]:
    await connect(db)
    await opt_in(db, world.project, **settings)
    number = await meeting_with_recording(client, db, world, transcript=transcript, participants=participants)
    if participants:
        resp = await submit_in_browser(client, world, who, number, kind, confirm_restricted=True)
    else:
        resp = await submit(client, world, who, number, kind)
    assert resp.status_code == 202, resp.text
    return number, await sent_job(db, resp.json()["id"])


def _parts(root: Path) -> list[Path]:
    return sorted(root.rglob("*.part"))


async def _job(db: AsyncSession, job_id: int) -> SpeechJob:
    job = await db.get(SpeechJob, job_id, populate_existing=True, options=[undefer(SpeechJob.pending_content)])
    assert job is not None
    return job


# ---------------------------------------------------------------------------
# Transcriptions
# ---------------------------------------------------------------------------


async def test_a_meeting_without_passages_gets_them_with_provenance(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    number, job = await _started(client, db_session, world, who="agent_for_author")
    service_job, file_id = job.service_job_id, job.service_file_id
    assert service_job is not None
    outcome = await take(db_session, world, ended(fake_speech, service_job))
    assert outcome == "imported"
    job = await _job(db_session, job.id)
    assert (job.status, job.result, job.cleanup_status) == ("succeeded", "imported", "done")
    [passage] = await passages_of(db_session, world, number)
    assert passage.text == "Good morning, everyone." and passage.text_origin == "transcription"
    assert (await meeting_of(db_session, world, number)).transcript_status != "verified"
    meeting = await meeting_of(db_session, world, number)
    [revision] = (
        await db_session.scalars(
            select(PassageRevision).where(
                PassageRevision.conversation_id == conversation_id_of(meeting.id), PassageRevision.action == "import"
            )
        )
    ).all()
    assert revision.user_id == world.user("agent_for_author").id
    assert revision.on_behalf_of_id == world.user("author").id and revision.api_key_id is not None
    # Nothing is left at the service; the receipts are kept.
    assert service_job not in fake_speech.jobs and fake_speech.files[file_id]["status"] == "deleted"
    assert [entry["what"] for entry in job.deletion_receipts or []] == ["job", "file"]
    assert all(entry["receipt_id"].startswith("receipt-") for entry in job.deletion_receipts or [])


async def test_a_meeting_with_passages_gets_a_pending_import(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    number, job = await _started(client, db_session, world, transcript=True)
    assert job.service_job_id is not None
    assert await take(db_session, world, ended(fake_speech, job.service_job_id)) == "pending"
    job = await _job(db_session, job.id)
    assert job.pending_content is not None and job.pending_expires_at is not None
    assert [p.text for p in await passages_of(db_session, world, number)] == ["We ship on Friday."]

    url = f"{world.base}{number}/speech/jobs/{job.id}/"
    preview = await call(client, world, "author", "GET", url + "preview/")
    assert preview.status_code == 200, preview.text
    assert preview.json()["passage_count"] == 1
    status = await call(client, world, "member", "GET", f"{world.base}{number}/speech/")
    assert status.status_code == 200
    assert "Good morning" not in status.text  # a job's status never carries the transcript
    assert (await call(client, world, "member", "GET", url + "preview/")).status_code == 403

    done = await call(client, world, "author", "POST", url + "import/", json={"mode": "append"})
    assert done.status_code == 200, done.text
    texts = [p.text for p in await passages_of(db_session, world, number)]
    assert texts == ["We ship on Friday.", "Good morning, everyone."]
    job = await _job(db_session, job.id)
    assert (job.result, job.pending_content) == ("imported", None)
    again = await call(client, world, "author", "POST", url + "import/", json={"mode": "append"})
    assert again.status_code == 404


async def test_a_pending_import_can_replace_the_transcript(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    number, job = await _started(client, db_session, world, transcript=True)
    assert job.service_job_id is not None
    await take(db_session, world, ended(fake_speech, job.service_job_id))
    url = f"{world.base}{number}/speech/jobs/{job.id}/import/"
    done = await call(client, world, "author", "POST", url, json={"mode": "replace"})
    assert done.status_code == 200, done.text
    assert [p.text for p in await passages_of(db_session, world, number)] == ["Good morning, everyone."]


async def test_pending_imports_follow_the_meetings_visibility(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    number, job = await _started(client, db_session, world, transcript=True, participants=("author", "participant"))
    assert job.service_job_id is not None
    await take(db_session, world, ended(fake_speech, job.service_job_id))
    base = f"{world.base}{number}/speech/"
    expected = {"participant": 200, "member": 404, "outsider": 404, "scoped": 404}
    for who, code in expected.items():
        assert (await call(client, world, who, "GET", base)).status_code == code, who
        assert (await call(client, world, who, "GET", f"{base}jobs/{job.id}/")).status_code == code, who
    preview = {"author": 200, "participant": 403, "member": 404, "outsider": 404, "scoped": 404}
    for who, code in preview.items():
        assert (await call(client, world, who, "GET", f"{base}jobs/{job.id}/preview/")).status_code == code, who


async def test_a_pending_import_expires_after_seven_days(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    _number, job = await _started(client, db_session, world, transcript=True)
    assert job.service_job_id is not None
    await take(db_session, world, ended(fake_speech, job.service_job_id))
    job = await _job(db_session, job.id)
    expires = job.pending_expires_at
    assert expires is not None and job.finished_at is not None
    assert expires - job.finished_at >= timedelta(days=7) - timedelta(seconds=5)
    assert await pending_imports.expire(db_session, expires - timedelta(seconds=1)) == 0
    report = await job_sweep.sweep(db_session, expires + timedelta(seconds=1))
    await settle(db_session, world)
    assert report.expired == 1
    job = await _job(db_session, job.id)
    assert (job.result, job.pending_content, job.pending_expires_at) == ("expired", None, None)


async def test_a_pending_import_is_hidden_and_dropped_once_redacted(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    number, job = await _started(client, db_session, world, transcript=True)
    assert job.service_job_id is not None
    await take(db_session, world, ended(fake_speech, job.service_job_id))

    async def redacted(_session: AsyncSession, _conversation_id: int) -> bool:
        return True

    monkeypatch.setattr(pending_imports.conversations, "has_redactions", redacted)
    preview = await call(client, world, "manager", "GET", f"{world.base}{number}/speech/jobs/{job.id}/preview/")
    assert preview.status_code == 404  # an API key never sees past a redaction
    assert await pending_imports.drop_redacted(db_session) == 1
    assert (await _job(db_session, job.id)).pending_content is None


async def test_a_pending_import_over_redactions_needs_an_administrator_in_a_browser(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    """A manager who may see past the redaction still may not import over it; the administrator may."""
    number, job = await _started(client, db_session, world, transcript=True)
    assert job.service_job_id is not None
    await take(db_session, world, ended(fake_speech, job.service_job_id))
    redacted = await client.post(
        f"{world.base}{number}/passages/1/redact/", json={}, headers=await browser_headers(client, "msr_author")
    )
    assert redacted.status_code == 200, redacted.text
    url = f"{world.base}{number}/speech/jobs/{job.id}/import/"
    body = {"mode": "append", "force_links": True, "force_redactions": True}
    await forget_audit_throttle()

    manager = await client.post(url, json=body, headers=await browser_headers(client, "msr_manager"))

    assert manager.status_code == 403, manager.text
    assert manager.json()["errors"][0]["code"] == "transcript_redactions_forbidden"
    assert [p.text for p in await passages_of(db_session, world, number)] == ["[redacted]"]
    assert (await _job(db_session, job.id)).result == "pending"
    refusals = await db_session.scalars(
        select(SecurityAuditLog.details).where(
            SecurityAuditLog.event_type == "meeting_transcript_import_refused",
            SecurityAuditLog.user_id == world.user("manager").id,
        )
    )
    assert [d["code"] for d in refusals] == ["transcript_redactions_forbidden"]

    admin = await client.post(url, json=body, headers=await browser_headers(client, "msr_admin"))

    assert admin.status_code == 200, admin.text
    texts = [p.text for p in await passages_of(db_session, world, number)]
    assert texts == ["[redacted]", "Good morning, everyone."]
    assert (await _job(db_session, job.id)).result == "imported"


async def test_a_redaction_made_while_the_result_is_imported_discards_it(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The meeting is redacted between the result's first check and the import: nothing is kept pending."""
    from specivo.conversations.services import transcript_service
    from specivo.services.speech import job_results

    number, job = await _started(client, db_session, world)
    assert job.service_job_id is not None
    checks = iter([False])

    async def redacted_after_first_check(_session: AsyncSession, _conversation_id: int) -> bool:
        return next(checks, True)

    async def redacted(_session: AsyncSession, _conversation_id: int) -> bool:
        return True

    monkeypatch.setattr(job_results.conversations, "has_redactions", redacted_after_first_check)
    monkeypatch.setattr(transcript_service.transcript_redaction, "has_redactions", redacted)

    assert await take(db_session, world, ended(fake_speech, job.service_job_id)) == "discarded"
    job = await _job(db_session, job.id)
    assert (job.result, job.pending_content) == ("discarded", None)
    assert await passages_of(db_session, world, number) == []


async def test_a_key_deleted_since_never_imports_with_the_accounts_own_rights(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    _number, job = await _started(client, db_session, world)
    assert job.service_job_id is not None and job.created_via_api_key_id is not None
    await db_session.execute(delete(ApiKey).where(ApiKey.id == job.created_via_api_key_id))
    await db_session.commit()
    await settle(db_session, world)
    assert await take(db_session, world, ended(fake_speech, job.service_job_id)) == "pending"


async def test_a_webhook_and_a_poll_of_the_same_end_import_once(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    number, job = await _started(client, db_session, world)
    service_job = job.service_job_id
    assert service_job is not None
    secret = "whsec_" + "c3BlZWNoLXdlYmhvb2stdGVzdC1zZWNyZXQtMzJieXQ="
    row = await db_session.get(SpeechConnection, 1, populate_existing=True)
    assert row is not None
    row.receiver_mode = "webhook"
    row.webhook_endpoint_id = "0193b2f0-1c2d-7e3f-8a4b-5c6d7e8f9a0b"
    row.webhook_secret_encrypted = secret_box.encrypt(secret, SPEECH_WEBHOOK_SECRET_PURPOSE)
    await db_session.commit()
    await settle(db_session, world)
    queued: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(handoff, "_send", lambda name, message: queued.append((name, message)))

    fake_speech.finish_job(service_job)
    headers, body = fake_speech.job_delivery(service_job, secret=secret)
    resp = await client.post("/api/v1/integrations/speech/webhook/", content=body, headers=headers)
    assert resp.status_code == 204, resp.text
    await SpeechPollService().run(db_session, job.submitted_at + timedelta(minutes=3))
    await settle(db_session, world)
    assert len(queued) == 1 and queued[0][0] == job_runner.EVENT_TASK
    assert await take(db_session, world, queued[0][1]) == "imported"
    assert await take(db_session, world, queued[0][1]) == "already_final"
    assert len(await passages_of(db_session, world, number)) == 1


async def test_a_poll_alone_brings_the_result(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    number, job = await _started(client, db_session, world)
    assert job.service_job_id is not None
    queued: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(handoff, "_send", lambda name, message: queued.append((name, message)))
    fake_speech.finish_job(job.service_job_id)
    await SpeechPollService().run(db_session, job.submitted_at + timedelta(minutes=3))
    await settle(db_session, world)
    [(task, message)] = queued
    assert task == job_runner.EVENT_TASK and message["source"] == "poll"
    assert await take(db_session, world, message) == "imported"
    assert len(await passages_of(db_session, world, number)) == 1


async def test_a_failed_job_is_recorded_told_and_cleaned_up(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    _number, job = await _started(client, db_session, world)
    assert job.service_job_id is not None
    await take(db_session, world, ended(fake_speech, job.service_job_id, "failed"))
    job = await _job(db_session, job.id)
    assert (job.status, job.error_code, job.cleanup_status) == ("failed", "no_speech", "done")


async def test_a_clean_up_the_service_refuses_is_retried_by_the_sweep(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    _number, job = await _started(client, db_session, world)
    assert job.service_job_id is not None
    fake_speech.fail_next("/v1/jobs/", 409, "job_active")
    await take(db_session, world, ended(fake_speech, job.service_job_id))
    assert (await _job(db_session, job.id)).cleanup_status == "failed"
    report = await job_sweep.sweep(db_session, job.submitted_at + timedelta(hours=1))
    await settle(db_session, world)
    assert report.cleaned == 1
    assert (await _job(db_session, job.id)).cleanup_status == "done"


# ---------------------------------------------------------------------------
# Conversions
# ---------------------------------------------------------------------------


async def test_a_playback_copy_keeps_the_original(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    number, job = await _started(client, db_session, world, kind="convert")
    original = job.attachment_id
    assert job.service_job_id is not None
    assert await take(db_session, world, ended(fake_speech, job.service_job_id)) == "stored"
    meeting = await meeting_of(db_session, world, number)
    assert meeting.media_original_attachment_id == original
    copy = await db_session.get(Attachment, meeting.media_attachment_id)
    assert copy is not None and copy.content_type == "audio/wav" and copy.filename == "playback.wav"
    assert meeting.media_probe_status == "pending"

    # Deleting the recording deletes the kept original too.
    assert (await call(client, world, "author", "DELETE", f"{world.base}{number}/media/")).status_code == 200
    meeting = await meeting_of(db_session, world, number)
    assert (meeting.media_attachment_id, meeting.media_original_attachment_id) == (None, None)
    assert await db_session.get(Attachment, original, populate_existing=True) is None


async def test_a_playback_copy_can_replace_the_original(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    number, job = await _started(client, db_session, world, kind="convert", playback_copy="replace_original")
    original = job.attachment_id
    assert job.service_job_id is not None
    assert await take(db_session, world, ended(fake_speech, job.service_job_id)) == "stored"
    # Until the copy is probed, the original is kept (a copy that fails its probe gives it back).
    meeting = await meeting_of(db_session, world, number)
    assert meeting.media_original_attachment_id == original and meeting.media_attachment_id != original
    assert await playback_copy.drop_replaced_original(db_session, meeting)
    await db_session.commit()
    meeting = await meeting_of(db_session, world, number)
    assert meeting.media_original_attachment_id is None
    assert await db_session.get(Attachment, original, populate_existing=True) is None


async def test_a_recording_that_already_is_a_copy_is_not_converted_again(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    number, job = await _started(client, db_session, world, kind="convert")
    assert job.service_job_id is not None
    assert await take(db_session, world, ended(fake_speech, job.service_job_id)) == "stored"
    again = await submit(client, world, "author", number, "convert")
    assert again.status_code == 409 and again.json()["errors"][0]["code"] == "already_converted"


async def test_a_requester_who_lost_the_meeting_gets_no_copy_and_the_service_is_cleaned(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    number, job = await _started(client, db_session, world, kind="convert")
    original = job.attachment_id
    assert job.service_job_id is not None
    await db_session.execute(
        delete(Member).where(Member.user_id == world.user("author").id, Member.project_id == world.project.id)
    )
    await db_session.commit()
    clear_role_cache(db_session)
    await settle(db_session, world)
    assert await take(db_session, world, ended(fake_speech, job.service_job_id)) == "discarded"
    job = await _job(db_session, job.id)
    assert (job.status, job.result, job.cleanup_status) == ("succeeded", "discarded", "done")
    assert job.service_job_id not in fake_speech.jobs
    meeting = await meeting_of(db_session, world, number)
    assert meeting.media_attachment_id == original and meeting.media_original_attachment_id is None
    assert _parts(upload_dir) == []


# ---------------------------------------------------------------------------
# Races and leftovers
# ---------------------------------------------------------------------------


async def test_an_end_that_beats_the_sends_commit_is_matched_by_its_client_ref(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    number, job = await _started(client, db_session, world)
    service_job = job.service_job_id
    assert service_job is not None
    # The row as it was before the send recorded the service's id.
    job.service_job_id = None
    await db_session.commit()
    message = ended(fake_speech, service_job)
    message["data"]["job"]["client_ref"] = job.client_ref
    assert await take(db_session, world, message) == "imported"
    job = await _job(db_session, job.id)
    assert job.service_job_id == service_job and job.result == "imported"
    assert len(await passages_of(db_session, world, number)) == 1


async def test_a_send_that_finishes_after_its_job_failed_never_reopens_it(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world)
    resp = await submit(client, world, "author", number)
    job = await _job(db_session, resp.json()["id"])
    await job_runner.fail(db_session, job, "upload_failed", "")
    await db_session.commit()
    assert not await job_runner._keep_sent(db_session, job.id, "0193b2f0-aaaa-7e3f-8a4b-5c6d7e8f9a0b", "running")
    job = await _job(db_session, job.id)
    assert job.status == "failed" and job.service_job_id == "0193b2f0-aaaa-7e3f-8a4b-5c6d7e8f9a0b"
    assert job.cleanup_status == "pending"  # what the service holds is deleted by the clean-up


async def test_a_recording_still_being_checked_waits_before_it_is_sent(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    later: list[tuple[list[int], int | None]] = []
    monkeypatch.setattr(job_runner, "queue_send", lambda ids, countdown=None: later.append((list(ids), countdown)))
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world, probed=False)
    resp = await submit(client, world, "author", number)
    assert resp.status_code == 202, resp.text
    job_id = resp.json()["id"]
    later.clear()
    assert not await job_runner.send(db_session, job_id)
    assert later == [([job_id], job_runner.PROBE_WAIT_SECONDS)] and fake_speech.uploads == []
    meeting = await meeting_of(db_session, world, number)
    meeting.media_probe_status = "unavailable"
    job = await _job(db_session, job_id)
    job.next_send_at = None  # the queued try comes back
    await db_session.commit()
    assert not await job_runner.send(db_session, job_id)
    job = await _job(db_session, job_id)
    assert (job.status, job.error_code) == ("failed", "media_not_checked") and fake_speech.uploads == []


async def test_a_requester_who_lost_the_project_before_the_send_sends_nothing(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world)
    resp = await submit(client, world, "author", number)
    await db_session.execute(
        delete(Member).where(Member.user_id == world.user("author").id, Member.project_id == world.project.id)
    )
    await db_session.commit()
    clear_role_cache(db_session)
    await settle(db_session, world)
    assert not await job_runner.send(db_session, resp.json()["id"])
    job = await _job(db_session, resp.json()["id"])
    assert (job.status, job.error_code) == ("failed", "requester_not_allowed") and fake_speech.uploads == []


async def test_a_deleted_meeting_leaves_nothing_at_the_service(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    number, job = await _started(client, db_session, world)
    service_job = job.service_job_id
    assert (await call(client, world, "manager", "DELETE", f"{world.base}{number}/")).status_code in (200, 204)
    report = await job_sweep.sweep(db_session, job.submitted_at + timedelta(minutes=5))
    await settle(db_session, world)
    assert report.orphaned == 1
    job = await _job(db_session, job.id)
    assert (job.meeting_id, job.status, job.error_code) == (None, "failed", "meeting_deleted")
    # The service still runs it (409 job_active): the next sweeps delete it once it has ended.
    assert job.cleanup_status == "failed"
    assert service_job is not None
    fake_speech.finish_job(service_job)
    await job_sweep.sweep(db_session, job.submitted_at + timedelta(minutes=15))
    await settle(db_session, world)
    job = await _job(db_session, job.id)
    assert job.cleanup_status == "done" and service_job not in fake_speech.jobs
    assert {entry["what"] for entry in job.deletion_receipts or []} == {"job", "file"}


async def test_job_ids_are_scoped_to_their_meeting(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    _number, job = await _started(client, db_session, world, transcript=True)
    assert job.service_job_id is not None
    await take(db_session, world, ended(fake_speech, job.service_job_id))
    other = int((await create_meeting(client, world))["number"])
    base = f"{world.base}{other}/speech/jobs/{job.id}/"
    assert (await call(client, world, "author", "GET", base)).status_code == 404
    assert (await call(client, world, "author", "GET", base + "preview/")).status_code == 404
    done = await call(client, world, "author", "POST", base + "import/", json={"mode": "append"})
    assert done.status_code == 404
    elsewhere = f"/api/v1/projects/{world.other.key}/meetings/1/speech/jobs/{job.id}/"
    assert (await call(client, world, "author", "GET", elsewhere)).status_code == 404


async def test_two_clean_ups_at_once_record_each_receipt_once(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    from specivo.services.speech import job_cleanup

    _number, job = await _started(client, db_session, world)
    assert job.service_job_id is not None
    await take(db_session, world, ended(fake_speech, job.service_job_id))
    for what in ("job", "file"):
        await job_cleanup._record(db_session, job.id, what, "")
    job = await _job(db_session, job.id)
    assert sorted(entry["what"] for entry in job.deletion_receipts or []) == ["file", "job"]


async def test_an_end_adopted_by_a_failed_row_still_cleans_the_service(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    _number, job = await _started(client, db_session, world)
    service_job = job.service_job_id
    assert service_job is not None
    # The row failed (its clean-up done) before the send recorded the service's id.
    job.service_job_id = None
    await job_runner.fail(db_session, job, "upload_failed", "")
    job.cleanup_status, job.cleanup_attempts = "failed", 20
    await db_session.commit()
    message = ended(fake_speech, service_job)
    message["data"]["job"]["client_ref"] = job.client_ref
    assert await take(db_session, world, message) == "already_final"
    job = await _job(db_session, job.id)
    assert (job.status, job.service_job_id, job.cleanup_status) == ("failed", service_job, "done")
    assert service_job not in fake_speech.jobs


async def test_a_late_send_of_an_ended_row_with_the_same_id_makes_its_clean_up_due(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    _number, job = await _started(client, db_session, world)
    assert job.service_job_id is not None
    await job_runner.fail(db_session, job, "cancelled", "")
    job.cleanup_status = "done"  # as if a clean-up ran before the service knew the job
    await db_session.commit()
    assert not await job_runner._keep_sent(db_session, job.id, job.service_job_id, "running")
    job = await _job(db_session, job.id)
    assert (job.status, job.cleanup_status) == ("cancelled", "pending")


async def test_one_chain_of_sends_per_job(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    later: list[tuple[list[int], int | None]] = []
    monkeypatch.setattr(job_runner, "queue_send", lambda ids, countdown=None: later.append((list(ids), countdown)))
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world, probed=False)
    job_id = (await submit(client, world, "author", number)).json()["id"]
    later.clear()

    # Waiting for the probe: one try queued; a second message and the sweep do not add another.
    assert not await job_runner.send(db_session, job_id)
    assert not await job_runner.send(db_session, job_id)
    job = await _job(db_session, job_id)
    assert later == [([job_id], job_runner.PROBE_WAIT_SECONDS)]
    assert await job_sweep.lost_uploads(db_session, job.submitted_at + timedelta(hours=2)) == []

    # Probed; a send holds the job: nobody else starts until its claim runs out.
    meeting = await meeting_of(db_session, world, number)
    meeting.media_probe_status = "ok"
    job = await _job(db_session, job_id)
    claimed = job_runner.utcnow()
    job.next_send_at = claimed + job_runner.SEND_CLAIM
    await db_session.commit()
    assert not await job_runner.send(db_session, job_id) and fake_speech.uploads == []
    assert await job_sweep.lost_uploads(db_session, claimed + timedelta(minutes=10)) == []
    assert await job_sweep.lost_uploads(db_session, claimed + timedelta(minutes=36)) == [job_id]
    # Its claim ran out (the send died): the next send takes the job and sends it once.
    job = await _job(db_session, job_id)
    job.next_send_at = claimed - timedelta(seconds=1)
    await db_session.commit()
    assert await job_runner.send(db_session, job_id)
    assert len(fake_speech.uploads) == 1
    assert (await _job(db_session, job_id)).next_send_at is None


async def test_a_job_ended_elsewhere_while_it_was_created_is_not_reopened(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import update

    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world)
    job_id = (await submit(client, world, "author", number)).json()["id"]
    create = job_runner._create_job

    async def ended_meanwhile(client: Any, request: Any) -> dict[str, Any]:
        created = await create(client, request)
        # Another session fails the job; this session's copy of the row is stale now.
        await db_session.execute(
            update(SpeechJob)
            .where(SpeechJob.id == job_id)
            .values(status="failed", error_code="cancelled", cleanup_status="done")
            .execution_options(synchronize_session=False)
        )
        return created

    monkeypatch.setattr(job_runner, "_create_job", ended_meanwhile)
    assert not await job_runner.send(db_session, job_id)
    job = await _job(db_session, job_id)
    assert job.status == "failed" and job.service_job_id is not None
    assert job.cleanup_status == "pending"
