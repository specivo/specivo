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
:func:`expire` (from the ``sweep-speech-jobs`` beat) drops what nobody took in
time: the content goes, the job's result becomes ``expired``.

**Redactions.** The service's transcript holds the words a redaction hides.
While the meeting has redactions, only someone who may see past them
(``conversations.can_see_redacted``: a person in a browser with
``manage_project``) is shown or may import a waiting transcript, checked again
after the import under the meeting's lock; :func:`drop_redacted` (the sweep)
drops a waiting transcript once its meeting is redacted, and none is kept for
a meeting that already has redactions when the result comes back. Importing
it into a meeting with redactions also needs the right to undo a redaction
(an instance administrator in a browser), as any import does: the import
service refuses anyone else (403 ``transcript_redactions_forbidden``).

**Purged redactions.** Once a redaction of the meeting was purged, its words
must be gone and no import is taken from anyone (the import service answers
403 ``transcript_purged_redactions``). The waiting transcript holds them, so
the purge ends it in its own transaction (:func:`end_purged`, registered as
the purge hook): the job becomes ``failed`` with that code, its content
dropped, audited as ``speech_job_failed`` and shown with the reason. The
sweep (:func:`drop_redacted`) ends the same way one kept while the purge ran,
and no waiting transcript is shown or imported meanwhile.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import select, update
from sqlalchemy.orm import undefer

from specivo.conversations import api as conversations
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.models.speech_job import (
    RESULT_DISCARDED,
    RESULT_EXPIRED,
    RESULT_IMPORTED,
    RESULT_PENDING,
    STATUS_FAILED,
    SpeechJob,
)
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
CODE_PURGED = conversations.CODE_PURGED_REDACTIONS
#: The reason a speech job of a meeting with a purged redaction shows (stored as the job's error text).
PURGED_MESSAGE = "Redacted text of this meeting was purged, so the speech transcript is not imported."


def _not_pending() -> AppError:
    return AppError(
        code=CODE_NOT_PENDING, message=_("This speech transcript is not waiting for an import."), status_code=404
    )


async def _redaction_refusal(session: AsyncSession, meeting: Meeting, actor: User) -> bool:
    """Whether the meeting's transcript has redactions *actor* may not see past (its text would come back).

    A purged redaction refuses everyone: nobody may import over it.
    """
    if not await conversations.has_redactions(session, meeting.conversation_id):
        return False
    if await conversations.has_purged_redactions(session, meeting.conversation_id):
        return True
    return not await conversations.can_see_redacted(session, actor, meeting.project_id)


async def pending_job(session: AsyncSession, meeting: Meeting, job_id: int, actor: User) -> SpeechJob:
    """The meeting's job *job_id* with a transcript waiting, unexpired; 404 otherwise.

    404 too while the meeting has redactions *actor* may not see past: the
    service's transcript holds the words they hide.
    """
    job = await session.scalar(
        select(SpeechJob)
        .where(SpeechJob.id == job_id, SpeechJob.meeting_id == meeting.id, SpeechJob.result == RESULT_PENDING)
        .options(undefer(SpeechJob.pending_content))
        .execution_options(populate_existing=True)
    )
    if job is None or job.pending_content is None or (job.pending_expires_at and job.pending_expires_at <= utcnow()):
        raise _not_pending()
    if await _redaction_refusal(session, meeting, actor):
        raise _not_pending()
    return job


async def latest_pending(session: AsyncSession, meeting: Meeting, actor: User) -> SpeechJob | None:
    """The meeting's newest job with a transcript waiting that *actor* may preview, or None (the meeting page)."""
    job = await session.scalar(
        select(SpeechJob)
        .where(
            SpeechJob.meeting_id == meeting.id,
            SpeechJob.result == RESULT_PENDING,
            SpeechJob.pending_expires_at > utcnow(),
        )
        .order_by(SpeechJob.id.desc())
        .limit(1)
    )
    if job is None or await _redaction_refusal(session, meeting, actor):
        return None
    return job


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


async def mark_imported(
    session: AsyncSession, job: SpeechJob, meeting: Meeting, actor: User, mode: str, imported: int
) -> None:
    """Take the job's transcript as imported, or 409 ``speech_import_done`` when another import took it first.

    Runs after the import, under the meeting's lock it took: a redaction made
    since the preview, which *actor* may not see past, refuses it (404) and the
    caller's rollback undoes the import.
    """
    if await _redaction_refusal(session, meeting, actor):
        raise _not_pending()
    job_id = job.id
    taken = await session.execute(
        update(SpeechJob)
        .where(SpeechJob.id == job_id, SpeechJob.result == RESULT_PENDING)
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
    await mark_imported(session, job, meeting, actor, upload.mode, done.imported)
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


async def end_purged_job(session: AsyncSession, job: SpeechJob, meeting: Meeting) -> None:
    """End *job* (locked) with ``transcript_purged_redactions``: a redaction of its meeting was purged.

    Its transcript, waiting or just fetched, is not kept; the job shows the
    reason and is audited as failed. The caller commits.
    """
    job.status = STATUS_FAILED
    job.result = RESULT_DISCARDED
    job.pending_content = None
    job.pending_expires_at = None
    job.error_code = CODE_PURGED
    job.error_message = PURGED_MESSAGE
    if job.finished_at is None:
        job.finished_at = utcnow()
    await session.flush()
    await job_runner.audit(session, AuditEvent.SPEECH_JOB_FAILED, job, meeting, error_code=CODE_PURGED)
    await job_runner.notify(session, job, meeting, "speech_failed")


async def end_purged(session: AsyncSession, conversation_id: int) -> None:
    """End the waiting transcripts of the meeting of *conversation_id*, a redaction of which was just purged.

    The purge hook (``conversations.register_purged``): it runs in the purge's
    transaction, which holds the meeting's lock.
    """
    await _end_purged(session, conversation_id)


async def _end_purged(session: AsyncSession, conversation_id: int) -> int:
    from specivo.models.meeting import Meeting as MeetingModel

    meeting = await session.scalar(select(MeetingModel).where(MeetingModel.conversation_id == conversation_id))
    if meeting is None:
        return 0
    jobs = await session.scalars(
        select(SpeechJob)
        .where(SpeechJob.meeting_id == meeting.id, SpeechJob.result == RESULT_PENDING)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    ended = jobs.all()
    for job in ended:
        await end_purged_job(session, job, meeting)
    return len(ended)


async def drop_redacted(session: AsyncSession) -> int:
    """Drop the waiting transcripts of meetings redacted (or purged) since they came back; how many.

    The service's transcript holds what a redaction hid: once the meeting has
    one, the transcript is not kept. One of a meeting with a purged redaction
    ends with ``transcript_purged_redactions`` (:func:`end_purged`). The caller commits.
    """
    from specivo.models.meeting import Meeting as MeetingModel

    rows = await session.execute(
        select(SpeechJob.id, MeetingModel.conversation_id)
        .join(MeetingModel, MeetingModel.id == SpeechJob.meeting_id)
        .where(SpeechJob.result == RESULT_PENDING)
    )
    dropped: list[int] = []
    purged: set[int] = set()
    for job_id, conversation_id in rows.all():
        if await conversations.has_purged_redactions(session, conversation_id):
            purged.add(conversation_id)
        elif await conversations.has_redactions(session, conversation_id):
            dropped.append(job_id)
    ended = 0
    for conversation_id in purged:
        ended += await _end_purged(session, conversation_id)
    if dropped:
        await session.execute(
            update(SpeechJob)
            .where(SpeechJob.id.in_(dropped), SpeechJob.result == RESULT_PENDING)
            .values(result=RESULT_EXPIRED, pending_content=None, pending_expires_at=None)
        )
    return len(dropped) + ended
