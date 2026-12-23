"""A speech transcript waiting for someone to import it into a meeting that already had passages.

The transcript stays on its job row (``pending_content``) for seven days
(``job_results.PENDING_DAYS``). It is previewed and imported as any uploaded
transcript, after the same access check (``transcript_access.authorize`` by
the caller, run again under the meeting's lock by the import): the dialog of
the meeting page and the REST routes take it with ``replace`` or ``append``,
and the confirmations the import asks for (links, redactions).

The import and the job's "imported" mark go in one transaction: the mark is a
conditional update, so of two imports at once only the first stays (the
second finds the job taken and is rolled back, 409 ``speech_import_done``).
:func:`expire` (beat task ``expire_speech_imports``) drops what nobody took in
time: the content goes, the job's result becomes ``expired``.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import select, update

from specivo.conversations import api as conversations
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.models.speech_job import RESULT_EXPIRED, RESULT_IMPORTED, RESULT_PENDING, SpeechJob
from specivo.services.security_audit_service import AuditEvent
from specivo.services.speech import job_runner

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.conversations.schemas.transcript import TranscriptImportOut
    from specivo.models.meeting import Meeting
    from specivo.models.user import User

FORMAT = "speech-transcript"
CODE_NOT_PENDING = "speech_import_not_pending"
CODE_DONE = "speech_import_done"


def _not_pending() -> AppError:
    return AppError(
        code=CODE_NOT_PENDING, message=_("This speech transcript is not waiting for an import."), status_code=404
    )


async def pending_job(session: AsyncSession, meeting: Meeting, job_id: int) -> SpeechJob:
    """The meeting's job *job_id* with a transcript waiting, unexpired; 404 otherwise."""
    job = await session.scalar(
        select(SpeechJob)
        .where(SpeechJob.id == job_id, SpeechJob.meeting_id == meeting.id, SpeechJob.result == RESULT_PENDING)
        .execution_options(populate_existing=True)
    )
    if job is None or job.pending_content is None or (job.pending_expires_at and job.pending_expires_at <= utcnow()):
        raise _not_pending()
    return job


async def latest_pending(session: AsyncSession, meeting: Meeting) -> SpeechJob | None:
    """The meeting's newest job with a transcript waiting, or None (what the meeting page offers)."""
    return await session.scalar(
        select(SpeechJob)
        .where(
            SpeechJob.meeting_id == meeting.id,
            SpeechJob.result == RESULT_PENDING,
            SpeechJob.pending_expires_at > utcnow(),
        )
        .order_by(SpeechJob.id.desc())
        .limit(1)
    )


def upload_of(
    job: SpeechJob, mode: str = "append", *, force_links: bool = False, force_redactions: bool = False
) -> conversations.TranscriptUpload:
    """The waiting transcript as an upload of the import."""
    return conversations.TranscriptUpload(
        content=bytes(job.pending_content or b""),
        filename="transcript.json",
        format=FORMAT,
        mode=mode,  # type: ignore[arg-type]
        force_links=force_links,
        force_redactions=force_redactions,
    )


async def mark_imported(session: AsyncSession, job: SpeechJob, meeting: Meeting, mode: str, imported: int) -> None:
    """Take the job's transcript as imported, or 409 ``speech_import_done`` when another import took it first."""
    taken = await session.execute(
        update(SpeechJob)
        .where(SpeechJob.id == job.id, SpeechJob.result == RESULT_PENDING)
        .values(result=RESULT_IMPORTED, pending_content=None, pending_expires_at=None, imported_at=utcnow())
        .returning(SpeechJob.id)
    )
    if taken.scalar_one_or_none() is None:
        raise AppError(code=CODE_DONE, message=_("This speech transcript was already imported."), status_code=409)
    await job_runner.audit(
        session, AuditEvent.SPEECH_RESULT_IMPORTED, job, meeting, mode=mode, imported=imported, automatic=False
    )


async def apply(
    session: AsyncSession,
    meeting: Meeting,
    actor: User,
    job: SpeechJob,
    upload: conversations.TranscriptUpload,
    request: Request | None = None,
) -> TranscriptImportOut:
    """Import the waiting transcript of *job* (the caller ran ``transcript_access.authorize``); see the module."""
    conversation = await conversations.get(session, meeting.conversation_id)
    done = await conversations.TranscriptService().import_(session, conversation, actor, upload, request)
    await mark_imported(session, job, meeting, upload.mode, done.imported)
    return done


async def expire(session: AsyncSession, now: datetime | None = None) -> int:
    """Drop the transcripts nobody imported in time; how many. The caller commits."""
    result = await session.execute(
        update(SpeechJob)
        .where(SpeechJob.result == RESULT_PENDING, SpeechJob.pending_expires_at <= (now or utcnow()))
        .values(result=RESULT_EXPIRED, pending_content=None, pending_expires_at=None)
        .returning(SpeechJob.id)
    )
    return len(result.scalars().all())
