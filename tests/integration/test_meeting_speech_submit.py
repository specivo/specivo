"""Starting a meeting's speech job: every switch refuses before anything is sent, then a minimal upload.

The refusals (no connection, a project not opted in, remote vendors the
project does not allow, restricted meetings, redactions, a download-only
recording, a job already open) leave no job row and no call at the fake
service. A job that may go uploads only the bytes with a generic file name
and a random ``client_ref``: no title, names or project key reach the
service. An agent needs its person to manage meetings, and both are recorded.
The upload task checks the switches again at the last moment.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.meeting import Meeting
from specivo.models.notification import Notification
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.speech import meeting_jobs
from specivo.testing.conftest_base import only_own_audit_rows
from tests.fixtures.speech_service import CAPABILITIES, FakeSpeechService
from tests.fixtures.speech_service import fake_speech as fake_speech  # the fixture, re-exported for pytest
from tests.integration.browser_session import token_headers
from tests.integration.meeting_world import World, build_world, call
from tests.integration.speech_jobs_world import (
    connect,
    jobs_of,
    meeting_of,
    meeting_with_recording,
    opt_in,
    sends,
    submit,
    submit_in_browser,
    upload_dir,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]
__all__ = ["fake_speech", "sends", "upload_dir"]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MSS")


def _remote_capabilities() -> dict[str, Any]:
    caps = json.loads(json.dumps(CAPABILITIES))
    caps["features"]["remote_engines"] = True
    return caps


async def _audit(db: AsyncSession, event: str) -> list[SecurityAuditLog]:
    rows = await db.execute(only_own_audit_rows(select(SecurityAuditLog).where(SecurityAuditLog.event_type == event)))
    return list(rows.scalars())


# ---------------------------------------------------------------------------
# Refusals: nothing is sent
# ---------------------------------------------------------------------------


async def test_without_a_connection_nothing_starts(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, fake_speech: FakeSpeechService
) -> None:
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world)
    resp = await submit(client, world, "author", number)
    assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "speech_not_available"
    assert await jobs_of(db_session, world, number) == [] and fake_speech.calls == []


async def test_a_project_that_did_not_opt_in_sends_nothing(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, fake_speech: FakeSpeechService
) -> None:
    await connect(db_session)
    number = await meeting_with_recording(client, db_session, world)
    for kind in ("transcribe", "convert"):
        resp = await submit(client, world, "author", number, kind)
        assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "speech_not_enabled"
    assert await jobs_of(db_session, world, number) == [] and fake_speech.calls == []


async def test_remote_vendors_need_the_projects_consent(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    await connect(db_session, capabilities=_remote_capabilities())
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world)
    refused = await submit(client, world, "author", number)
    assert refused.status_code == 409 and refused.json()["errors"][0]["code"] == "remote_not_allowed"
    assert fake_speech.calls == [] and sends == []

    await opt_in(db_session, world.project, allow_remote_vendors=True)
    started = await submit(client, world, "author", number)
    assert started.status_code == 202, started.text
    assert started.json()["options"]["processing"] == "any"


async def test_a_local_only_service_ignores_the_remote_setting(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, sends: list[int]
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world)
    started = await submit(client, world, "author", number)
    assert started.status_code == 202, started.text
    body = started.json()
    assert body["options"] == {"language": "auto", "diarization": "preferred", "processing": "local"}
    assert body["status"] == "queued" and body["delivery"] == "poll"
    assert sends == [body["id"]]
    [row] = await _audit(db_session, "speech_job_submitted")
    assert row.details["media_sent_external"] is True and row.details["service_host"] == "speech.example.test"
    assert row.details["size_bytes"] == 64 * 1024 and row.details["automatic"] is False


async def test_a_redacted_meeting_is_refused(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world)

    async def redacted(_session: AsyncSession, _conversation_id: int) -> bool:
        return True

    monkeypatch.setattr(meeting_jobs.conversations, "withholds_recording", redacted)
    for kind in ("transcribe", "convert"):
        resp = await submit(client, world, "author", number, kind)
        assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "redacted_meeting"
    assert fake_speech.calls == []


async def test_a_download_only_recording_is_never_sent(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, sends: list[int]
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world)
    meeting = await meeting_of(db_session, world, number)
    meeting.media_probe_status = "failed"
    meeting.media_probe = {"attempts": 1, "download_only": True}
    await db_session.commit()
    resp = await submit(client, world, "author", number)
    assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "media_download_only"
    assert sends == []


async def test_one_open_job_per_kind(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, sends: list[int]
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world)
    assert (await submit(client, world, "author", number)).status_code == 202
    again = await submit(client, world, "author", number)
    assert again.status_code == 409 and again.json()["errors"][0]["code"] == "speech_job_open"
    assert (await submit(client, world, "author", number, "convert")).status_code == 202


async def test_a_meeting_without_a_recording_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: World, sends: list[int]
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = int((await call(client, world, "author", "POST", world.base, json={
        "title": "No recording", "starts_at": "2026-12-03T10:00:00", "timezone": "Asia/Bangkok",
    })).json()["number"])  # fmt: skip
    resp = await submit(client, world, "author", number)
    assert resp.status_code == 409 and resp.json()["errors"][0]["code"] == "no_recording"


async def test_a_reader_without_manage_meetings_cannot_start(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, sends: list[int]
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world)
    assert (await submit(client, world, "member", number)).status_code == 403
    assert (await submit(client, world, "outsider", number)).status_code == 404
    assert sends == []


# ---------------------------------------------------------------------------
# Restricted meetings
# ---------------------------------------------------------------------------


async def test_a_restricted_meeting_needs_a_participant_and_a_persons_confirmation(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, sends: list[int]
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    participants = ("author", "participant", "agent_for_author")
    number = await meeting_with_recording(client, db_session, world, participants=participants)

    unconfirmed = await submit_in_browser(client, world, "author", number)
    assert unconfirmed.status_code == 409, unconfirmed.text
    error = unconfirmed.json()["errors"][0]
    assert error["code"] == "confirmation_required"
    assert error["details"] == {"service_host": "speech.example.test", "processing": "local"}

    non_participant = await submit_in_browser(client, world, "manager", number, confirm_restricted=True)
    assert non_participant.status_code in (403, 404), non_participant.text
    if non_participant.status_code == 403:
        assert non_participant.json()["errors"][0]["code"] in ("restricted_meeting", "forbidden")

    # The confirmation is a person's, in the browser: not an agent's, not an API key's, not a login token's.
    by_agent = await submit(client, world, "agent_for_author", number, confirm_restricted=True)
    by_key = await submit(client, world, "author", number, confirm_restricted=True)
    token = await token_headers(client, world.user("author").login)
    by_token = await client.post(
        f"{world.base}{number}/speech/transcribe/", json={"confirm_restricted": True}, headers=token
    )
    for refused in (by_agent, by_key, by_token):
        assert refused.status_code == 403, refused.text
        assert refused.json()["errors"][0]["code"] == "person_confirmation_required"
    assert sends == [] and await jobs_of(db_session, world, number) == []

    confirmed = await submit_in_browser(client, world, "author", number, confirm_restricted=True)
    assert confirmed.status_code == 202, confirmed.text
    [job] = await jobs_of(db_session, world, number)
    assert job.confirmed_restricted is True and job.automatic is False


async def test_the_mcp_tool_never_sends_a_restricted_meeting(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, sends: list[int]
) -> None:
    from specivo.core.exceptions import AppError
    from specivo.mcp.tools.meeting_speech import _meeting_speech

    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world, participants=("author", "agent_for_author"))
    agent = world.user("agent_for_author")
    ref = f"meeting:{world.project.key}/{number}"
    status = await _meeting_speech(db_session, agent, ref, "status")
    assert "a person must send it from the browser" in status
    with pytest.raises(AppError) as refused:
        await _meeting_speech(db_session, agent, ref, "transcribe")
    assert refused.value.code == "person_confirmation_required"
    assert sends == []


async def test_auto_transcribe_never_sends_a_restricted_meeting(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, sends: list[int]
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project, auto_transcribe=True)
    restricted = await meeting_with_recording(client, db_session, world, participants=("author", "participant"))
    assert await jobs_of(db_session, world, restricted) == []

    open_meeting = await meeting_with_recording(client, db_session, world)
    [job] = await jobs_of(db_session, world, open_meeting)
    assert job.automatic is True and job.kind == "transcribe"
    assert sends == [job.id]


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------


async def test_an_agent_for_a_person_who_may_not_manage_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, sends: list[int]
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world)
    resp = await submit(client, world, "agent", number)  # works for member, a Viewer
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == "on_behalf_of_not_permitted"
    assert sends == []


async def test_an_agent_for_a_manager_records_both_principals(
    client: AsyncClient, db_session: AsyncSession, world: World, upload_dir: Path, sends: list[int]
) -> None:
    await connect(db_session)
    await opt_in(db_session, world.project)
    number = await meeting_with_recording(client, db_session, world)
    resp = await submit(client, world, "agent_for_author", number)
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["requested_by_id"] == world.user("agent_for_author").id
    assert body["on_behalf_of_id"] == world.user("author").id
    assert body["origin"] == "agent"
    [job] = await jobs_of(db_session, world, number)
    assert job.submitted_via_key is True and job.created_via_api_key_id is not None


# ---------------------------------------------------------------------------
# The upload
# ---------------------------------------------------------------------------


async def test_the_upload_carries_no_title_names_or_project_key(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    from specivo.services.speech import job_runner

    await connect(db_session)
    await opt_in(db_session, world.project, language=["en", "th"])
    number = await meeting_with_recording(client, db_session, world)
    job_id = (await submit(client, world, "author", number)).json()["id"]
    assert await job_runner.send(db_session, job_id)
    [job] = await jobs_of(db_session, world, number)
    [upload] = fake_speech.uploads
    assert upload.filename == "recording.mp3" and upload.content_type == "audio/mpeg"
    assert upload.fields == {"client_ref": job.client_ref} and upload.size == 64 * 1024
    [request] = fake_speech.job_requests
    assert request == {
        "type": "transcription",
        "file_id": job.service_file_id,
        "word_timings": "preferred",
        "diarization": "preferred",
        "processing": "local",
        "client_ref": job.client_ref,
        "language": "auto",
        "language_candidates": ["en", "th"],
        "code_switching": "segments",
    }
    sent = json.dumps([upload.fields, upload.filename, request]).lower()
    for secret in ("quarterly planning", world.project.key.lower(), world.user("author").login.lower(), "mss"):
        assert secret not in sent
    assert job.status == "queued" and job.service_job_id in fake_speech.jobs
    # A second send (a resent message) makes no second copy.
    assert not await job_runner.send(db_session, job_id)
    assert len(fake_speech.uploads) == 1


async def test_the_upload_checks_the_switches_again(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    from specivo.services.speech import job_runner

    await connect(db_session, capabilities=_remote_capabilities())
    await opt_in(db_session, world.project, allow_remote_vendors=True)
    first = await meeting_with_recording(client, db_session, world)
    remote_job = (await submit(client, world, "author", first)).json()["id"]
    restricted_later = await meeting_with_recording(client, db_session, world)
    restricted_job = (await submit(client, world, "author", restricted_later)).json()["id"]

    await opt_in(db_session, world.project, allow_remote_vendors=False)
    meeting = await meeting_of(db_session, world, restricted_later)
    meeting.visibility = "participants"
    await db_session.commit()
    await opt_in(db_session, world.project, allow_remote_vendors=True)
    assert not await job_runner.send(db_session, restricted_job)

    await opt_in(db_session, world.project, allow_remote_vendors=False)
    assert not await job_runner.send(db_session, remote_job)
    assert fake_speech.uploads == []
    by_meeting = {first: "remote_not_allowed", restricted_later: "restricted_meeting"}
    for number, code in by_meeting.items():
        [job] = await jobs_of(db_session, world, number)
        assert (job.status, job.error_code) == ("failed", code)
    failed = await db_session.scalars(
        select(Notification).where(Notification.user_id == world.user("author").id, Notification.meeting_id.in_(
            select(Meeting.id).where(Meeting.project_id == world.project.id)
        ))
    )  # fmt: skip
    assert len(list(failed.all())) >= 1


async def test_an_api_key_cannot_switch_speech_on(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    url = f"/api/v1/projects/{world.project.key}/"
    replace = await call(client, world, "manager", "PATCH", url, json={"speech": {"playback_copy": "replace_original"}})
    assert replace.status_code == 403 and replace.json()["errors"][0]["code"] == "api_key_not_allowed"
    refused = await call(client, world, "manager", "PATCH", url, json={"speech": {"enabled": True}})
    assert refused.status_code == 403 and refused.json()["errors"][0]["code"] == "api_key_not_allowed"

    await opt_in(db_session, world.project, auto_transcribe=True)
    off = await call(client, world, "manager", "PATCH", url, json={"speech": {"enabled": False}})
    assert off.status_code == 200, off.text
    assert off.json()["speech"]["enabled"] is False
    [row] = await _audit(db_session, "project_speech_settings_changed")
    assert row.details["old"]["enabled"] is True and row.details["new"]["enabled"] is False
