"""Shared set-up of the meeting speech job tests: a connected fake service, opted-in projects, recordings.

Nothing reaches a real speech service or a broker: every client talks to the
fake (``tests.fixtures.speech_service``), the upload task is replaced by a
list of the job ids it would send (``sends``), and a job's end is handed to
``job_runner.take_event`` by the test, as the hand-off's task would.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Passage
from specivo.core import secret_box
from specivo.models.meeting import Meeting
from specivo.models.project import Project
from specivo.models.speech_connection import SPEECH_API_KEY_PURPOSE, SPEECH_CONNECTION_ID, SpeechConnection
from specivo.models.speech_job import SpeechJob
from specivo.schemas.speech_jobs import SPEECH_SETTING
from specivo.services import attachment_service
from specivo.services.speech import job_runner
from tests.factories.meeting import conversation_id_of
from tests.fixtures import meeting_media as samples
from tests.fixtures.speech_service import BASE_URL, CAPABILITIES, VALID_KEY, FakeSpeechService
from tests.integration.browser_session import browser_headers
from tests.integration.meeting_world import World, call, create_meeting

VTT = b"WEBVTT\n\n00:00:01.000 --> 00:00:04.000\n<v Alex Kim>We ship on Friday.</v>\n"


@pytest.fixture
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    return target


@pytest.fixture
def sends(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The job ids the committed submits would upload (no broker)."""
    queued: list[int] = []

    def take(job_ids: Any, countdown: int | None = None) -> int:
        queued.extend(job_ids)
        return len(queued)

    monkeypatch.setattr(job_runner, "queue_send", take)
    return queued


async def connect(
    db: AsyncSession, *, mode: str = "poll", capabilities: dict[str, Any] | None = None
) -> SpeechConnection:
    row = SpeechConnection(
        id=SPEECH_CONNECTION_ID,
        base_url=BASE_URL,
        api_key_encrypted=secret_box.encrypt(VALID_KEY, SPEECH_API_KEY_PURPOSE),
        receiver_mode=mode,
        enabled=True,
        capabilities=capabilities if capabilities is not None else CAPABILITIES,
    )
    db.add(row)
    await db.commit()
    return row


async def opt_in(db: AsyncSession, project: Project, **values: Any) -> None:
    """Store the project's speech settings directly (a person's change, not through a key)."""
    row = await db.get(Project, project.id, populate_existing=True)
    assert row is not None
    row.settings = {**(row.settings or {}), SPEECH_SETTING: {"enabled": True, **values}}
    await db.commit()


async def meeting_with_recording(
    client: AsyncClient,
    db: AsyncSession,
    world: World,
    *,
    participants: tuple[str, ...] | None = None,
    transcript: bool = False,
    probed: bool = True,
) -> int:
    """A meeting with an uploaded recording, its probe passed unless *probed* is False (no media worker here)."""
    fields: dict[str, Any] = {"title": "Quarterly planning"}
    if participants is not None:
        fields.update(
            visibility="participants", participants=[{"user_id": world.user(name).id} for name in participants]
        )
    number = int((await create_meeting(client, world, **fields))["number"])
    if transcript:
        files = {"file": ("call.vtt", VTT, "text/vtt")}
        resp = await call(client, world, "author", "POST", f"{world.base}{number}/transcript/", files=files)
        assert resp.status_code == 201, resp.text
    files = {"file": ("call.mp3", samples.mp3(64 * 1024), "audio/mpeg")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)
    assert resp.status_code == 201, resp.text
    if probed:
        meeting = await meeting_of(db, world, number)
        meeting.media_probe_status = "ok"
        await db.commit()
    return number


async def submit(
    client: AsyncClient, world: World, who: str, number: int, kind: str = "transcribe", **body: Any
) -> Response:
    return await call(client, world, who, "POST", f"{world.base}{number}/speech/{kind}/", json=body)


async def submit_in_browser(
    client: AsyncClient, world: World, who: str, number: int, kind: str = "transcribe", **body: Any
) -> Response:
    """The submit of *who* signed in to the browser (session cookie and CSRF token), as a restricted meeting needs."""
    headers = await browser_headers(client, world.user(who).login)
    return await client.post(f"{world.base}{number}/speech/{kind}/", json=body, headers=headers)


async def jobs_of(db: AsyncSession, world: World, number: int) -> list[SpeechJob]:
    meeting = await meeting_of(db, world, number)
    rows = await db.scalars(
        select(SpeechJob)
        .where(SpeechJob.meeting_id == meeting.id)
        .order_by(SpeechJob.id)
        .execution_options(populate_existing=True)
    )
    return list(rows.all())


async def settle(db: AsyncSession, world: World) -> None:
    """Reload the world's rows after a service committed (a commit expires them; async access cannot reload)."""
    for row in (world.project, world.other, *world.users.values()):
        await db.refresh(row)


async def take(db: AsyncSession, world: World, message: dict[str, Any]) -> str:
    """Hand one event of the service to the job runner, as the Celery task does."""
    outcome = await job_runner.take_event(db, message)
    await settle(db, world)
    return outcome


async def meeting_of(db: AsyncSession, world: World, number: int) -> Meeting:
    await settle(db, world)
    meeting = await db.scalar(
        select(Meeting)
        .where(Meeting.project_id == world.project.id, Meeting.number == number)
        .execution_options(populate_existing=True)
    )
    assert meeting is not None
    return meeting


async def passages_of(db: AsyncSession, world: World, number: int) -> list[Passage]:
    meeting = await meeting_of(db, world, number)
    rows = await db.scalars(
        select(Passage).where(Passage.conversation_id == conversation_id_of(meeting.id)).order_by(Passage.number)
    )
    return list(rows.all())


def ended(fake: FakeSpeechService, service_job_id: str, status: str = "succeeded") -> dict[str, Any]:
    """The hand-off's message for the end of a job, as the poll sends it."""
    job = fake.finish_job(service_job_id, status)
    return {
        "event_type": f"job.{status}",
        "event_id": f"poll:{service_job_id}:{uuid.uuid4().hex[:6]}",
        "source": "poll",
        "data": {"job": dict(job)},
    }


async def sent_job(db: AsyncSession, job_id: int) -> SpeechJob:
    """Run the upload of *job_id* against the fake; the job after it."""
    assert await job_runner.send(db, job_id)
    job = await db.get(SpeechJob, job_id, populate_existing=True)
    assert job is not None and job.service_job_id is not None
    return job
