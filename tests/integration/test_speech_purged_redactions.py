"""A speech transcript never comes into a meeting with a purged redaction; its job ends with the reason.

The speech service's transcript of the recording holds the words a purge
deleted. A result that comes back after the purge is not kept: the job ends
``failed`` with ``transcript_purged_redactions`` (audited as
``speech_job_failed``). A transcript already waiting for an import is ended
the same way by the purge itself, in its transaction; one kept while the
purge ran is ended by the sweep. Nobody, the administrator in a browser
included, can import it afterwards, and the meeting's passages stay as
they were.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from specivo.models.security_audit import SecurityAuditLog
from specivo.models.speech_job import SpeechJob
from specivo.services.speech import pending_imports
from tests.fixtures.speech_service import FakeSpeechService
from tests.fixtures.speech_service import fake_speech as fake_speech  # the fixture, re-exported for pytest
from tests.integration.browser_session import browser_headers
from tests.integration.meeting_world import World, build_world, forget_audit_throttle
from tests.integration.speech_jobs_world import (
    connect,
    ended,
    meeting_with_recording,
    opt_in,
    passages_of,
    sends,
    sent_job,
    submit,
    take,
    upload_dir,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]
__all__ = ["fake_speech", "sends", "upload_dir"]

PURGED = "transcript_purged_redactions"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "SPR")


async def _started(client: AsyncClient, db: AsyncSession, world: World) -> tuple[int, SpeechJob]:
    """A meeting with one passage and a transcription sent for its recording."""
    await connect(db)
    await opt_in(db, world.project)
    number = await meeting_with_recording(client, db, world, transcript=True)
    resp = await submit(client, world, "author", number, "transcribe")
    assert resp.status_code == 202, resp.text
    return number, await sent_job(db, resp.json()["id"])


async def _redact_and_purge(client: AsyncClient, world: World, number: int) -> None:
    author = await browser_headers(client, world.user("author").login)
    resp = await client.post(f"{world.base}{number}/passages/1/redact/", json={}, headers=author)
    assert resp.status_code == 200, resp.text
    admin = await browser_headers(client, world.user("admin").login)
    listed = await client.get(f"{world.base}{number}/redactions/", headers=admin)
    [item] = listed.json()["items"]
    resp = await client.post(
        f"{world.base}{number}/redactions/{item['id']}/purge/", json={"confirm": True}, headers=admin
    )
    assert resp.status_code == 200, resp.text


async def _job(db: AsyncSession, job_id: int) -> SpeechJob:
    job = await db.get(SpeechJob, job_id, populate_existing=True, options=[undefer(SpeechJob.pending_content)])
    assert job is not None
    return job


def _ended_purged(job: SpeechJob) -> bool:
    return (job.status, job.result, job.error_code, job.pending_content, job.pending_expires_at) == (
        "failed",
        "discarded",
        PURGED,
        None,
        None,
    )


async def _failure_rows(db: AsyncSession, job: SpeechJob) -> list[dict]:
    rows = await db.scalars(
        select(SecurityAuditLog.details).where(
            SecurityAuditLog.event_type == "speech_job_failed", SecurityAuditLog.resource_id == job.meeting_id
        )
    )
    return [d for d in rows if d.get("job_id") == job.id]


async def test_a_result_after_the_purge_ends_the_job_with_the_reason(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    number, job = await _started(client, db_session, world)
    assert job.service_job_id is not None
    await _redact_and_purge(client, world, number)

    outcome = await take(db_session, world, ended(fake_speech, job.service_job_id))

    assert outcome == PURGED
    job = await _job(db_session, job.id)
    assert _ended_purged(job) and job.error_message and "purged" in job.error_message
    assert [p.text for p in await passages_of(db_session, world, number)] == ["[redacted]"]
    assert [d["error_code"] for d in await _failure_rows(db_session, job)] == [PURGED]


async def test_the_purge_ends_a_waiting_transcript_and_nobody_imports_it(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    number, job = await _started(client, db_session, world)
    assert job.service_job_id is not None
    assert await take(db_session, world, ended(fake_speech, job.service_job_id)) == "pending"

    await _redact_and_purge(client, world, number)

    job = await _job(db_session, job.id)
    assert _ended_purged(job)
    assert [d["error_code"] for d in await _failure_rows(db_session, job)] == [PURGED]
    await forget_audit_throttle()
    url = f"{world.base}{number}/speech/jobs/{job.id}/import/"
    body = {"mode": "append", "force_links": True, "force_redactions": True}
    admin = await client.post(url, json=body, headers=await browser_headers(client, world.user("admin").login))
    assert admin.status_code == 404, admin.text
    assert [p.text for p in await passages_of(db_session, world, number)] == ["[redacted]"]


async def test_the_sweep_ends_a_transcript_kept_while_the_purge_ran(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
) -> None:
    number, job = await _started(client, db_session, world)
    assert job.service_job_id is not None
    assert await take(db_session, world, ended(fake_speech, job.service_job_id)) == "pending"
    content = (await _job(db_session, job.id)).pending_content
    expires = (await _job(db_session, job.id)).pending_expires_at
    await _redact_and_purge(client, world, number)
    # The result was kept pending in a transaction the purge did not see: put it back as it would be.
    await db_session.execute(
        update(SpeechJob)
        .where(SpeechJob.id == job.id)
        .values(
            status="succeeded", result="pending", error_code=None, pending_content=content, pending_expires_at=expires
        )
    )
    await db_session.commit()
    preview = await client.get(
        f"{world.base}{number}/speech/jobs/{job.id}/preview/",
        headers=await browser_headers(client, world.user("admin").login),
    )
    assert preview.status_code == 404  # not shown to anyone, administrators included

    assert await pending_imports.drop_redacted(db_session) == 1
    await db_session.commit()

    job = await _job(db_session, job.id)
    assert _ended_purged(job)
    # Ended once by the purge, once more by the sweep: each end is audited with the code.
    assert [d["error_code"] for d in await _failure_rows(db_session, job)] == [PURGED, PURGED]


async def test_a_purge_between_the_first_check_and_keeping_it_pending_ends_the_job(
    client: AsyncClient,
    db_session: AsyncSession,
    world: World,
    upload_dir: Path,
    fake_speech: FakeSpeechService,
    sends: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The meeting has passages, so the result would wait; a purge lands before it is kept."""
    from specivo.services.speech import job_results

    number, job = await _started(client, db_session, world)
    assert job.service_job_id is not None
    checks = iter([False])

    async def purged_after_first_check(_session: AsyncSession, _conversation_id: int) -> bool:
        return next(checks, True)

    monkeypatch.setattr(job_results.conversations, "has_purged_redactions", purged_after_first_check)

    assert await take(db_session, world, ended(fake_speech, job.service_job_id)) == PURGED
    job = await _job(db_session, job.id)
    assert _ended_purged(job) and job.cleanup_status in ("pending", "done")
    assert [p.text for p in await passages_of(db_session, world, number)] == ["We ship on Friday."]
