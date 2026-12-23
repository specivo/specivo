"""What the meeting page, the REST status route and the MCP tool show of a meeting's speech jobs.

A reader who may open the meeting sees its jobs: kind, status, result,
error code, the options sent, who asked and for whom (ids), the deletion
receipts. Never a transcript's text (a pending import is read through its
preview, which needs ``manage_meetings``). The availability says whether a
job may start now and, when not, the first refusal's code
(``meeting_jobs.refusal``), without the person's own rights: the start
checks them.

Two things depend on who reads:

- **The service's details** (``error_message``, ``warnings``, ``models``)
  can echo what was said or name the instance's setup: only a reader who
  holds ``manage_meetings`` in the project gets them
  (:func:`sees_service_details`; an agent only while its person holds it
  too, ``agent_read_guard.holds``). Others get them empty.
- **Who asked, by name** ("How was this transcript made" on the meeting
  page): only members of the project and instance administrators
  (:func:`sees_names`). Anyone else reads "a project member", or "an agent"
  for a service account. REST and MCP give ids only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from specivo.models.meeting import VISIBILITY_PARTICIPANTS
from specivo.models.speech_job import KIND_CONVERT, KIND_TRANSCRIBE, RESULT_IMPORTED, SpeechJob
from specivo.schemas.speech_jobs import SpeechAvailabilityOut, SpeechJobOut, SpeechStatusOut
from specivo.services import agent_read_guard
from specivo.services.api_key_scope import admin_reaches
from specivo.services.permission_service import Permission, membership_roles
from specivo.services.speech import meeting_jobs
from specivo.services.speech.connection import get_connection, service_host

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.project import Project
    from specivo.models.user import User

#: Jobs listed per meeting, newest first.
LISTED_JOBS = 20


async def sees_service_details(session: AsyncSession, project: Project, reader: User) -> bool:
    """Whether *reader* gets the service's error text, warnings and models (see the module docstring)."""
    return await agent_read_guard.holds(session, reader, Permission.MANAGE_MEETINGS, project.id)


async def sees_names(session: AsyncSession, project: Project, reader: User) -> bool:
    """Whether *reader* sees who asked for a job by name: a project member or an administrator (module docstring)."""
    if reader.is_anonymous:
        return False
    return admin_reaches(reader, project.id) or await membership_roles(session, reader, project) is not None


def job_out(job: SpeechJob, *, details: bool) -> SpeechJobOut:
    """The job as REST and MCP give it; *details* (:func:`sees_service_details`) adds the service's own text."""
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
        error_message=job.error_message if details else None,
        warnings=list(job.warnings or []) if details else [],
        models=list(job.models or []) if details else [],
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


async def kind_refusals(
    session: AsyncSession, project: Project, meeting: Meeting, actor: User
) -> dict[str, str | None]:
    """Per kind (transcribe, convert), the code of the first refusal (confirmation aside), or None when it may start.

    The submit's own checks (``meeting_jobs.refusal``), without the person's
    ``manage_meetings``: the meeting page offers the actions only to people who
    hold it, and the start checks it again.
    """
    refusals: dict[str, str | None] = {}
    for kind in (KIND_TRANSCRIBE, KIND_CONVERT):
        _plan, error = await meeting_jobs.refusal(session, project, meeting, actor, kind, confirm=True)
        refusals[kind] = error.code if error is not None else None
    return refusals


async def availability(session: AsyncSession, project: Project, meeting: Meeting, actor: User) -> SpeechAvailabilityOut:
    """Whether a transcription and a conversion may start now (confirmation aside); see the module."""
    connection = await get_connection(session)
    refusals = await kind_refusals(session, project, meeting, actor)
    reason = next((code for code in refusals.values() if code is not None and code != meeting_jobs.CODE_OPEN), None)
    return SpeechAvailabilityOut(
        transcribe=refusals[KIND_TRANSCRIBE] is None,
        convert=refusals[KIND_CONVERT] is None,
        reason=reason,
        service_host=service_host(connection.base_url) if connection is not None and connection.base_url else None,
        processing=meeting_jobs.processing_of(connection),
        restricted=meeting.visibility == VISIBILITY_PARTICIPANTS,
    )


async def status(session: AsyncSession, project: Project, meeting: Meeting, actor: User) -> SpeechStatusOut:
    details = await sees_service_details(session, project, actor)
    return SpeechStatusOut(
        availability=await availability(session, project, meeting, actor),
        jobs=[job_out(job, details=details) for job in await jobs_of(session, meeting)],
    )


async def one_job(
    session: AsyncSession, project: Project, meeting: Meeting, job_id: int, actor: User
) -> SpeechJobOut | None:
    """One job of *meeting* as *actor* may read it, or None when the meeting has no such job."""
    job = await job_of(session, meeting, job_id)
    if job is None:
        return None
    return job_out(job, details=await sees_service_details(session, project, actor))


def latest_by_kind(jobs: list[SpeechJob]) -> dict[str, SpeechJob]:
    """The newest job of each kind among *jobs* (newest first, as :func:`jobs_of` gives them)."""
    latest: dict[str, SpeechJob] = {}
    for job in jobs:
        latest.setdefault(job.kind, job)
    return latest


def transcript_maker(jobs: list[SpeechJob]) -> SpeechJob | None:
    """The job whose transcript the meeting holds now: the newest transcription imported, or None.

    "How was this transcript made" on the meeting page reads its provenance
    (origin, who asked and for whom), the models the service named and its warnings.
    """
    return next((job for job in jobs if job.kind == KIND_TRANSCRIBE and job.result == RESULT_IMPORTED), None)
