"""What the meeting page, the REST status route and the MCP tool show of a meeting's speech jobs.

A reader who may open the meeting sees its jobs: kind, status, result,
errors, the service's warnings and models, the options sent, who asked and
for whom, the deletion receipts. Never a transcript's text (a pending import
is read through its preview, which needs ``manage_meetings``). The
availability says whether a job may start now and, when not, the first
refusal's code (``meeting_jobs.refusal``), without the person's own rights:
the start checks them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.models.meeting import VISIBILITY_PARTICIPANTS
from specivo.models.speech_job import KIND_CONVERT, KIND_TRANSCRIBE, SpeechJob
from specivo.schemas.speech_jobs import SpeechAvailabilityOut, SpeechJobOut, SpeechStatusOut
from specivo.services.speech import meeting_jobs
from specivo.services.speech.connection import get_connection, service_host

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.project import Project
    from specivo.models.user import User

#: Jobs listed per meeting, newest first.
LISTED_JOBS = 20


def job_out(job: SpeechJob) -> SpeechJobOut:
    receipts = [
        str(entry["receipt_id"])
        for entry in job.deletion_receipts or []
        if isinstance(entry, dict) and entry.get("receipt_id")
    ]
    return SpeechJobOut(
        id=job.id,
        kind=job.kind,
        status=job.status,
        result=job.result,
        error_code=job.error_code,
        error_message=job.error_message,
        warnings=list(job.warnings or []),
        models=list(job.models or []),
        delivery=job.delivery,
        delivery_note=job.delivery_note,
        options=dict(job.options or {}),
        media_size_bytes=job.media_size_bytes,
        media_duration_ms=job.media_duration_ms,
        requested_by_id=job.created_by_id,
        on_behalf_of_id=job.created_on_behalf_of_id,
        origin=job.origin,
        pending_expires_at=job.pending_expires_at,
        imported_at=job.imported_at,
        cleanup_status=job.cleanup_status,
        deletion_receipts=receipts,
        submitted_at=job.submitted_at,
        finished_at=job.finished_at,
    )


async def jobs_of(session: AsyncSession, meeting: Meeting) -> list[SpeechJob]:
    rows = await session.scalars(
        select(SpeechJob).where(SpeechJob.meeting_id == meeting.id).order_by(SpeechJob.id.desc()).limit(LISTED_JOBS)
    )
    return list(rows.all())


async def job_of(session: AsyncSession, meeting: Meeting, job_id: int) -> SpeechJob | None:
    return await session.scalar(select(SpeechJob).where(SpeechJob.id == job_id, SpeechJob.meeting_id == meeting.id))


async def availability(session: AsyncSession, project: Project, meeting: Meeting, actor: User) -> SpeechAvailabilityOut:
    """Whether a transcription and a conversion may start now (confirmation aside); see the module."""
    connection = await get_connection(session)
    answers: dict[str, bool] = {}
    reason: str | None = None
    for kind in (KIND_TRANSCRIBE, KIND_CONVERT):
        _plan, error = await meeting_jobs.refusal(session, project, meeting, actor, kind, confirm=True)
        answers[kind] = error is None
        if error is not None and reason is None and error.code != meeting_jobs.CODE_OPEN:
            reason = error.code
    return SpeechAvailabilityOut(
        transcribe=answers[KIND_TRANSCRIBE],
        convert=answers[KIND_CONVERT],
        reason=reason,
        service_host=service_host(connection.base_url) if connection is not None and connection.base_url else None,
        processing=meeting_jobs.processing_of(connection),
        restricted=meeting.visibility == VISIBILITY_PARTICIPANTS,
    )


async def status(session: AsyncSession, project: Project, meeting: Meeting, actor: User) -> SpeechStatusOut:
    return SpeechStatusOut(
        availability=await availability(session, project, meeting, actor),
        jobs=[job_out(job) for job in await jobs_of(session, meeting)],
    )
