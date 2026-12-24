"""Delete what the speech service holds of a meeting job once Specivo has its end.

After a job ends (succeeded, failed, cancelled), :func:`clean` deletes the job
at the service (``DELETE /v1/jobs/{id}``, which since service 0.4.0 also
deletes its transcript and output files), then the uploaded source file
(``DELETE /v1/files/{id}``). Each answer's deletion receipt is kept on the job
row (``deletion_receipts``: what, receipt id, when) and audited as
``speech_service_deleted``. A 404 counts as deleted (nothing is held). A job
the service still runs (``409 job_active``) or a service that cannot be
reached leaves the clean-up ``failed``; the sweep (beat task
``sweep-speech-jobs``) tries again, at most ``MAX_ATTEMPTS`` times; after the
last one the job keeps ``cleanup_status`` ``failed`` (shown in its status) and
a warning is logged. Two clean-ups at once (the event's and the sweep's)
record each receipt once.
The database transaction ends before each call.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from specivo.core import secret_box
from specivo.core.utils import utcnow
from specivo.models.speech_job import CLEANUP_DONE, CLEANUP_FAILED, CLEANUP_PENDING, OPEN_STATUSES, SpeechJob
from specivo.services.security_audit_service import AuditEvent
from specivo.services.speech.client import SpeechApiError, SpeechError
from specivo.services.speech.connection import get_connection, make_client, read_api_key

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.services.speech.client import SpeechClient

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 20
WHAT_JOB = "job"
WHAT_FILE = "file"


def _deleted(job: SpeechJob) -> set[str]:
    return {str(entry.get("what")) for entry in job.deletion_receipts or [] if isinstance(entry, dict)}


def _due(job: SpeechJob) -> list[tuple[str, str]]:
    """What is left to delete: ``(what, service id)`` pairs, the job first."""
    done = _deleted(job)
    due = []
    if job.service_job_id and WHAT_JOB not in done:
        due.append((WHAT_JOB, job.service_job_id))
    if job.service_file_id and WHAT_FILE not in done:
        due.append((WHAT_FILE, job.service_file_id))
    return due


def mark_due(job: SpeechJob) -> bool:
    """Make the clean-up of a final *job* due again when the service may still hold something of it; whether it did.

    For a service job or file learned after the job ended (an end that beat the
    send, a send that finished late): its clean-up may already be done or
    given up, and would never run again.
    """
    if job.status in OPEN_STATUSES or not _due(job):
        return False
    job.cleanup_status = CLEANUP_PENDING
    if (job.cleanup_attempts or 0) >= MAX_ATTEMPTS:
        job.cleanup_attempts = 0
    return True


async def _delete(client: SpeechClient, what: str, service_id: str) -> str:
    """Delete one thing; its receipt id ('' when none came, a 404 included). Raises on a failure to retry."""
    try:
        result = await (client.delete_job(service_id) if what == WHAT_JOB else client.delete_file(service_id))
    except SpeechApiError as exc:
        if exc.status == 404:
            return ""
        raise
    return result.receipt_id or ""


async def _locked(session: AsyncSession, job_id: int) -> SpeechJob | None:
    return await session.scalar(
        select(SpeechJob).where(SpeechJob.id == job_id).with_for_update().execution_options(populate_existing=True)
    )


async def _record(session: AsyncSession, job_id: int, what: str, receipt: str) -> None:
    job = await _locked(session, job_id)
    if job is None or what in _deleted(job):
        await session.commit()
        return
    entry: dict[str, Any] = {"what": what, "receipt_id": receipt or None, "deleted_at": utcnow().isoformat()}
    job.deletion_receipts = [*(job.deletion_receipts or []), entry]
    from specivo.services.speech import job_runner

    meeting = await job_runner.meeting_of(session, job)
    if meeting is not None:
        details = {"what": what, "receipt_id": receipt or None}
        await job_runner.audit(session, AuditEvent.SPEECH_SERVICE_DELETED, job, meeting, **details)
    await session.commit()


async def _finish(session: AsyncSession, job_id: int, ok: bool) -> str:
    job = await _locked(session, job_id)
    if job is None:
        await session.commit()
        return "gone"
    job.cleanup_attempts = (job.cleanup_attempts or 0) + 1
    job.cleanup_status = CLEANUP_DONE if ok and not _due(job) else CLEANUP_FAILED
    if job.cleanup_status == CLEANUP_FAILED and job.cleanup_attempts >= MAX_ATTEMPTS:
        logger.warning(
            "Speech job %d: gave up deleting its job and file at the service after %d attempts", job_id, MAX_ATTEMPTS
        )
    await session.commit()
    return job.cleanup_status


async def _client_args(session: AsyncSession) -> tuple[str, str] | None:
    connection = await get_connection(session)
    if connection is None or connection.api_key_encrypted is None:
        return None
    try:
        key = read_api_key(connection)
    except secret_box.SecretUnreadableError:
        return None
    return (connection.base_url, key) if key else None


async def clean(session: AsyncSession, job_id: int) -> str:
    """Delete at the service what it holds of a final job; the clean-up status (or why nothing ran)."""
    job = await session.get(SpeechJob, job_id, populate_existing=True)
    if job is None or job.status in OPEN_STATUSES or job.cleanup_status not in (CLEANUP_PENDING, CLEANUP_FAILED):
        await session.commit()
        return "not_due"
    due = _due(job)
    args = await _client_args(session)
    await session.commit()
    if not due:
        return await _finish(session, job_id, True)
    if args is None:
        return await _finish(session, job_id, False)
    ok = True
    async with make_client(*args) as client:
        for what, service_id in due:
            try:
                receipt = await _delete(client, what, service_id)
            except (SpeechError, ValueError) as exc:
                logger.info("Speech job %d: could not delete the %s at the service (%s)", job_id, what, exc)
                ok = False
                break
            await _record(session, job_id, what, receipt)
    return await _finish(session, job_id, ok)


async def due_ids(session: AsyncSession, limit: int = 50) -> list[int]:
    """Final jobs whose clean-up is still due (the sweep's work), oldest first."""
    rows = await session.scalars(
        select(SpeechJob.id)
        .where(
            SpeechJob.status.not_in(OPEN_STATUSES),
            SpeechJob.cleanup_status.in_((CLEANUP_PENDING, CLEANUP_FAILED)),
            SpeechJob.cleanup_attempts < MAX_ATTEMPTS,
        )
        .order_by(SpeechJob.finished_at)
        .limit(limit)
    )
    return list(rows.all())
