"""A meeting's speech job after the request: upload, hand the result on, fail, tell whoever asked.

- :func:`send` (task ``send_speech_job``, queued once the job's row is
  committed): the switches are checked again (a connection or project turned
  off, remote vendors the project no longer allows, a recording gone or
  redacted since, a meeting restricted since without a confirmation, refuses
  it; the processing policy sent is the one the settings give now), then the recording is
  streamed to ``POST /v1/files`` with a generic name (``recording.<ext>``) and
  the job's random ``client_ref``, and the transcription or conversion is
  created. Both carry idempotency keys derived from ``client_ref``, so a retry
  (the sweep sends again a job the broker lost) never makes a second copy. No
  database transaction stays open during the calls.
- :func:`open_jobs` is the polling fallback's source: the meeting jobs the
  service runs (``speech.polling``).
- :func:`take_event` (task ``take_speech_job_event``, registered in the
  hand-off for ``job.succeeded``, ``job.failed`` and ``job.cancelled``): a
  webhook and a poll end here alike; the hand-off claims a job's end once, and
  a job already final here is left as it is. Success goes to
  ``job_results``; a failure is recorded with the service's code. Either way
  the job and its source are then deleted at the service (``job_cleanup``).
- Every end is audited (``speech_job_succeeded``, ``speech_job_failed``) and
  told to whoever asked, or the person an agent asked for, when they may still
  open the meeting (a ``meeting`` notification).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from specivo.conversations import api as conversations
from specivo.core import secret_box
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.models.attachment import Attachment
from specivo.models.meeting import VISIBILITY_PARTICIPANTS, Meeting
from specivo.models.notification import NotificationReason, change_entry
from specivo.models.project import Project
from specivo.models.speech_job import (
    CLEANUP_PENDING,
    ERROR_CODE_MAX,
    ERROR_MESSAGE_MAX,
    KIND_CONVERT,
    OPEN_STATUSES,
    STATUS_CANCELLED,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    SpeechJob,
)
from specivo.services import meeting_notifications
from specivo.services.attachment_service import AttachmentService
from specivo.services.meeting_media_access import download_only
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService
from specivo.services.speech.client import SpeechClient, SpeechError
from specivo.services.speech.connection import get_connection, make_client, read_api_key
from specivo.services.speech.meeting_jobs import remote_allowed
from specivo.services.speech.polling import OpenJob
from specivo.services.speech.project_settings import settings_of

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.speech_connection import SpeechConnection

logger = logging.getLogger(__name__)

SEND_TASK = "specivo.tasks.speech.send_speech_job"
EVENT_TASK = "specivo.tasks.speech.take_speech_job_event"
_CHUNK = 1024 * 1024
_audit = SecurityAuditService()


def queue_send(job_ids: Iterable[int]) -> int:
    """Queue ``send_speech_job`` for each job; how many went. Never raises (the sweep sends what was lost)."""
    from specivo.tasks import celery_app

    queued = 0
    for job_id in sorted(set(job_ids)):
        try:
            celery_app.send_task(SEND_TASK, args=[job_id], retry=False)
        except Exception as exc:  # noqa: BLE001 - a dead broker must not fail the request; the sweep retries
            logger.warning("Could not queue the upload of speech job %d (%s)", job_id, type(exc).__name__)
            continue
        queued += 1
    return queued


async def open_jobs(session: AsyncSession) -> list[OpenJob]:
    """The meeting jobs the service holds and Specivo has no result for (the poll's source)."""
    rows = await session.execute(
        select(SpeechJob.service_job_id, SpeechJob.submitted_at)
        .where(SpeechJob.status.in_(OPEN_STATUSES), SpeechJob.service_job_id.is_not(None))
        .order_by(SpeechJob.submitted_at)
        .limit(1000)
    )
    return [OpenJob(service_job_id=str(job_id), submitted_at=at) for job_id, at in rows.all()]


# ---------------------------------------------------------------------------
# Audit and notifications
# ---------------------------------------------------------------------------


async def audit(session: AsyncSession, event: AuditEvent, job: SpeechJob, meeting: Meeting, **details: Any) -> None:
    await _audit.log_event(
        session,
        event,
        user_id=job.created_by_id,
        resource_type="meeting",
        resource_id=meeting.id,
        project_id=meeting.project_id,
        details={"kind": job.kind, "job_id": job.id, "number": meeting.number, **details},
    )


async def notify(session: AsyncSession, job: SpeechJob, meeting: Meeting, change: str) -> None:
    """Tell whoever asked (an agent's person) that the job ended, when they may still open the meeting."""
    from specivo.services.meeting_visibility import reader_ids

    person = job.created_on_behalf_of_id or job.created_by_id
    if person is None:
        return
    await meeting_notifications.notify(
        session,
        meeting,
        None,
        {person: [change_entry(change, None, None)]},
        await reader_ids(session, meeting),
        NotificationReason.AUTHOR,
    )


def _clip(value: object, limit: int) -> str:
    return " ".join(str(value).split())[:limit]


async def fail(session: AsyncSession, job: SpeechJob, code: str, message: str) -> None:
    """Mark *job* failed with *code*, audit it, tell whoever asked; the caller commits.

    When the service holds anything of the job, its clean-up becomes due.
    """
    meeting = await session.get(Meeting, job.meeting_id)
    job.status = STATUS_CANCELLED if code == "cancelled" else STATUS_FAILED
    job.error_code = _clip(code, ERROR_CODE_MAX) or "failed"
    job.error_message = _clip(message, ERROR_MESSAGE_MAX) or None
    job.finished_at = utcnow()
    if job.service_file_id or job.service_job_id:
        job.cleanup_status = CLEANUP_PENDING
    await session.flush()
    if meeting is not None:
        await audit(session, AuditEvent.SPEECH_JOB_FAILED, job, meeting, error_code=job.error_code)
        await notify(session, job, meeting, "speech_failed")


# ---------------------------------------------------------------------------
# Send
# ---------------------------------------------------------------------------


Refusal = tuple[str, str]


def _switch_refusal(connection: SpeechConnection | None, project: Project | None) -> Refusal | None:
    if connection is None or not connection.enabled or connection.api_key_encrypted is None:
        return "speech_not_available", _("No speech service is connected to this instance.")
    if project is None or not settings_of(project).enabled:
        return "speech_not_enabled", _("This project does not send recordings to the speech service.")
    if remote_allowed(connection.capabilities) and not settings_of(project).allow_remote_vendors:
        return "remote_not_allowed", _("The speech service may use remote vendors, which this project does not allow.")
    return None


async def _meeting_refusal(session: AsyncSession, job: SpeechJob, meeting: Meeting | None) -> Refusal | None:
    if meeting is None or job.attachment_id is None or job.attachment_id != meeting.media_attachment_id:
        return "no_recording", _("The recording changed or was deleted before it was sent.")
    if await conversations.has_redactions(session, meeting.conversation_id):
        return "redacted_meeting", _("Parts of this meeting's transcript were redacted before it was sent.")
    if download_only(meeting):
        return "media_download_only", _("The recording could not be checked safely, so it is not sent anywhere.")
    if meeting.visibility == VISIBILITY_PARTICIPANTS and (job.automatic or not job.confirmed_restricted):
        return "restricted_meeting", _("The meeting was restricted before its recording was sent.")
    return None


async def _send_refusal(session: AsyncSession, job: SpeechJob) -> Refusal | None:
    """Why a queued job may no longer go (the switches checked again at the last moment), or None.

    When it may, the processing policy sent becomes the one the settings give now.
    """
    connection = await get_connection(session)
    project = await session.get(Project, job.project_id)
    refused = _switch_refusal(connection, project)
    if refused is None:
        refused = await _meeting_refusal(session, job, await session.get(Meeting, job.meeting_id))
    if refused is None and connection is not None and project is not None and job.kind != KIND_CONVERT:
        remote = remote_allowed(connection.capabilities) and settings_of(project).allow_remote_vendors
        job.options = {**(job.options or {}), "processing": "any" if remote else "local"}
    return refused


async def _chunks(path: Path) -> AsyncIterator[bytes]:
    with path.open("rb") as handle:
        while chunk := await asyncio.to_thread(handle.read, _CHUNK):
            yield chunk


def _transcription_body(job: SpeechJob, file_id: str) -> dict[str, Any]:
    options = job.options or {}
    body: dict[str, Any] = {
        "file_id": file_id,
        "word_timings": "preferred",
        "diarization": options.get("diarization", "preferred"),
        "processing": options.get("processing", "local"),
        "client_ref": job.client_ref,
    }
    language = options.get("language", "auto")
    if isinstance(language, list):
        body.update(language="auto", language_candidates=list(language), code_switching="segments")
    else:
        body["language"] = language
    return body


def _conversion_body(job: SpeechJob, file_id: str) -> dict[str, Any]:
    return {"file_id": file_id, "preset": "playback", "loudness": "speech", "client_ref": job.client_ref}


async def _upload(client: SpeechClient, job: SpeechJob, attachment: Attachment) -> str:
    path = AttachmentService.upload_dir() / attachment.disk_filename
    suffix = Path(attachment.disk_filename).suffix.lstrip(".").lower()
    name = f"recording.{suffix}" if suffix.isalnum() else "recording.bin"
    created = await client.upload_file(
        lambda: _chunks(path),
        filename=name,
        content_type=attachment.content_type or "application/octet-stream",
        client_ref=job.client_ref,
        idempotency_key=f"{job.client_ref}-file",
    )
    file_id = created.get("id")
    if not isinstance(file_id, str):
        raise SpeechError("The service did not name the uploaded file")
    return file_id


async def _create_job(client: SpeechClient, job: SpeechJob, file_id: str) -> dict[str, Any]:
    key = f"{job.client_ref}-job"
    if job.kind == KIND_CONVERT:
        return await client.create_conversion(_conversion_body(job, file_id), idempotency_key=key)
    return await client.create_transcription(_transcription_body(job, file_id), idempotency_key=key)


async def _locked(session: AsyncSession, job_id: int) -> SpeechJob | None:
    return await session.scalar(select(SpeechJob).where(SpeechJob.id == job_id).with_for_update())


async def _fail_by_id(session: AsyncSession, job_id: int, code: str, message: str) -> None:
    job = await _locked(session, job_id)
    if job is not None and job.status == STATUS_QUEUED and job.service_job_id is None:
        await fail(session, job, code, message)
    await session.commit()


@dataclass(slots=True)
class _Ready:
    base_url: str
    api_key: str
    attachment: Attachment


async def _ready(session: AsyncSession, job: SpeechJob) -> _Ready | Refusal:
    """What the upload needs, or why the job may not go."""
    refused = await _send_refusal(session, job)
    if refused is not None:
        return refused
    connection = await get_connection(session)
    attachment = await session.get(Attachment, job.attachment_id) if job.attachment_id else None
    try:
        api_key = read_api_key(connection) if connection is not None else None
    except secret_box.SecretUnreadableError:
        api_key = None
    if connection is None or api_key is None or attachment is None:
        return "speech_not_available", _("The speech service's key cannot be read.")
    return _Ready(connection.base_url, api_key, attachment)


async def _transfer(session: AsyncSession, job: SpeechJob, ready: _Ready) -> dict[str, Any] | Refusal:
    """Upload the recording (unless it already went) and create the job; the service's job, or the failure."""
    async with make_client(ready.base_url, ready.api_key) as client:
        try:
            file_id = job.service_file_id or await _upload(client, job, ready.attachment)
        except (SpeechError, OSError, ValueError) as exc:
            return _error_code(exc), str(exc)
        await _keep(session, job.id, service_file_id=file_id)
        try:
            return await _create_job(client, job, file_id)
        except (SpeechError, ValueError) as exc:
            return _error_code(exc), str(exc)


async def send(session: AsyncSession, job_id: int) -> bool:
    """Upload a queued job's recording and create its job at the service; whether it was sent now."""
    job = await session.get(SpeechJob, job_id, populate_existing=True)
    if job is None or job.status != STATUS_QUEUED or job.service_job_id is not None:
        await session.commit()
        return False
    ready = await _ready(session, job)
    if isinstance(ready, tuple):
        await _fail_by_id(session, job_id, *ready)
        return False
    await session.commit()  # nothing stays open during the upload
    created = await _transfer(session, job, ready)
    if isinstance(created, tuple):
        await _fail_by_id(session, job_id, *created)
        return False
    service_job_id = created.get("id")
    if not isinstance(service_job_id, str):
        await _fail_by_id(session, job_id, "bad_response", "The service did not name the job")
        return False
    status = STATUS_RUNNING if created.get("status") == STATUS_RUNNING else STATUS_QUEUED
    await _keep(session, job_id, service_job_id=service_job_id[:100], status=status)
    return True


def _error_code(exc: Exception) -> str:
    if isinstance(exc, SpeechError):
        return exc.code
    return "upload_failed"


async def _keep(session: AsyncSession, job_id: int, **values: Any) -> None:
    job = await _locked(session, job_id)
    if job is not None:
        for name, value in values.items():
            setattr(job, name, value)
    await session.commit()


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


def as_dict(value: object) -> dict[str, Any]:
    """*value* when it is a JSON object, else an empty one."""
    return value if isinstance(value, dict) else {}


def _service_error(resource: dict[str, Any], status: str) -> tuple[str, str]:
    error = as_dict(resource.get("error"))
    code, message = error.get("code"), error.get("message")
    return (code if isinstance(code, str) else status), (message if isinstance(message, str) else "")


async def take_event(session: AsyncSession, message: dict[str, Any]) -> str:
    """Act on the end of a job handed off by the webhook or the poll; what was done (for the log)."""
    from specivo.services.speech import job_cleanup, job_results

    resource = as_dict(as_dict(message.get("data")).get("job"))
    service_job_id = resource.get("id")
    if not isinstance(service_job_id, str):
        return "no_job"
    job = await session.scalar(select(SpeechJob).where(SpeechJob.service_job_id == service_job_id).with_for_update())
    if job is None:
        await session.commit()
        logger.info("Speech event %s names no meeting job; dropped", message.get("event_id"))
        return "unknown_job"
    if not job.is_open:
        await session.commit()
        return "already_final"
    status = resource.get("status")
    if status == "succeeded":
        outcome = await job_results.take_success(session, job, resource)
    else:
        code, text = _service_error(resource, "cancelled" if status == "cancelled" else "failed")
        await fail(session, job, "cancelled" if status == "cancelled" else code, text)
        await session.commit()
        outcome = job.status
    await job_cleanup.clean(session, job.id)
    return outcome


async def mark_api_failure(session: AsyncSession, job: SpeechJob, exc: SpeechError) -> None:
    """Fail *job* for an error of a call that fetched its result."""
    await fail(session, job, f"result_{exc.code}"[:ERROR_CODE_MAX], str(exc))
