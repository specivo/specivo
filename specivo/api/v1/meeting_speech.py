"""Meeting speech API: send a meeting's recording to the speech service, and take its transcript.

``GET /projects/{key}/meetings/{n}/speech/`` answers whether a transcription
or a conversion may start now (and the first reason why not) and the
meeting's jobs, newest first, for anyone who may open the meeting
(``view_meetings``, 404 otherwise). ``GET .../speech/jobs/{id}/`` answers one.
Neither carries any transcript text; the service's ``error_message``,
``warnings`` and ``models`` only for a reader with ``manage_meetings`` (and an
agent's person), empty for others; who asked is given by id only
(``specivo.services.speech.job_status``).

``POST .../speech/transcribe/`` and ``POST .../speech/convert/`` start a job
(202, the job). Like every meetings write they need ``manage_meetings`` on a
meeting the caller may open, and an agent's person must hold it too. Nothing
leaves without the instance connection (409 ``speech_not_available``), the
project's opt-in (409 ``speech_not_enabled``), the project allowing remote
vendors when the service may use them (409 ``remote_not_allowed``), an
uploaded recording (409 ``no_recording``) and no redaction in the transcript
(409 ``redacted_meeting``). A restricted meeting is sent only by a
participant or an instance administrator (403 ``restricted_meeting``), in a
browser session (an agent, API key or login token gets 403
``person_confirmation_required``), with ``confirm_restricted`` (409
``confirmation_required``, whose details name the service host and processing). One open job per kind (409
``speech_job_open``). See ``specivo.services.speech.meeting_jobs``.

A transcript that came back for a meeting that already had passages waits on
its job for seven days: ``GET .../speech/jobs/{id}/preview/`` reports it as
the transcript import's preview does, and ``POST .../speech/jobs/{id}/import/``
imports it (``replace`` or ``append``, with the import's confirmations). Both
run the transcript import's access check (``manage_meetings``; 404 for a job
with no transcript waiting). See ``specivo.services.speech.pending_imports``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.api import TranscriptService
from specivo.conversations.api import get as get_conversation
from specivo.conversations.schemas.transcript import TranscriptImportOut, TranscriptPreviewOut
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError
from specivo.core.i18n import gettext as _
from specivo.core.security import get_current_user
from specivo.models.speech_job import KIND_CONVERT, KIND_TRANSCRIBE
from specivo.models.user import User
from specivo.schemas.speech_jobs import SpeechImportIn, SpeechJobOut, SpeechStatusOut, SpeechSubmitIn
from specivo.services import transcript_access
from specivo.services.meeting_lookup import find_meeting
from specivo.services.permission_service import Permission
from specivo.services.speech import job_status, meeting_jobs, pending_imports

router = APIRouter(tags=["meetings"])

_PATH = "/projects/{project_key}/meetings/{number:int}/speech/"

_SUBMIT_RESPONSES: dict[int | str, dict[str, object]] = {
    403: {"description": "manage_meetings missing, or restricted_meeting: only a participant may send it"},
    409: {
        "description": "speech_not_available, speech_not_enabled, remote_not_allowed, no_recording, "
        "redacted_meeting, confirmation_required (details: service_host, processing), speech_job_open"
    },
}


def _job_not_found() -> NotFoundError:
    return NotFoundError(_("Speech job not found"))


@router.get(_PATH, response_model=SpeechStatusOut)
async def speech_status(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SpeechStatusOut:
    """Whether the recording may go to the speech service now, and the meeting's jobs."""
    project, meeting = await find_meeting(db, project_key, number, current_user, request=request)
    return await job_status.status(db, project, meeting, current_user)


@router.get(_PATH + "jobs/{job_id:int}/", response_model=SpeechJobOut)
async def speech_job(
    project_key: str,
    number: int,
    job_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SpeechJobOut:
    """One speech job of the meeting (no transcript text)."""
    project, meeting = await find_meeting(db, project_key, number, current_user, request=request)
    job = await job_status.one_job(db, project, meeting, job_id, current_user)
    if job is None:
        raise _job_not_found()
    return job


async def _submit(
    kind: str, project_key: str, number: int, body: SpeechSubmitIn, request: Request, user: User, db: AsyncSession
) -> SpeechJobOut:
    project, meeting = await find_meeting(db, project_key, number, user, Permission.MANAGE_MEETINGS, request=request)
    job = await meeting_jobs.submit(
        db, project, meeting, user, kind, confirm_restricted=body.confirm_restricted, request=request
    )
    await db.commit()
    # The submitter holds manage_meetings (and so does an agent's person: the submit's guard checked it).
    return job_status.job_out(job, details=True, ids=None)  # the ids are the submitter and its person


@router.post(
    _PATH + "transcribe/",
    response_model=SpeechJobOut,
    status_code=status.HTTP_202_ACCEPTED,
    responses=_SUBMIT_RESPONSES,
)
async def speech_transcribe(
    project_key: str,
    number: int,
    request: Request,
    body: SpeechSubmitIn | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SpeechJobOut:
    """Send the meeting's recording to the speech service for a transcript; see the module docstring."""
    return await _submit(KIND_TRANSCRIBE, project_key, number, body or SpeechSubmitIn(), request, current_user, db)


@router.post(
    _PATH + "convert/",
    response_model=SpeechJobOut,
    status_code=status.HTTP_202_ACCEPTED,
    responses=_SUBMIT_RESPONSES,
)
async def speech_convert(
    project_key: str,
    number: int,
    request: Request,
    body: SpeechSubmitIn | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> SpeechJobOut:
    """Send the meeting's recording to the speech service for a playback copy; see the module docstring."""
    return await _submit(KIND_CONVERT, project_key, number, body or SpeechSubmitIn(), request, current_user, db)


@router.get(_PATH + "jobs/{job_id:int}/preview/", response_model=TranscriptPreviewOut)
async def speech_import_preview(
    project_key: str,
    number: int,
    job_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> TranscriptPreviewOut:
    """What importing the job's waiting transcript would store; stores nothing."""
    _project, meeting = await transcript_access.authorize(db, project_key, number, current_user, request)
    job = await pending_imports.pending_job(db, meeting, job_id, current_user)
    conversation = await get_conversation(db, meeting.conversation_id)
    return await TranscriptService().preview(db, pending_imports.upload_of(job), conversation=conversation)


@router.post(_PATH + "jobs/{job_id:int}/import/", response_model=TranscriptImportOut)
async def speech_import(
    project_key: str,
    number: int,
    job_id: int,
    body: SpeechImportIn,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> TranscriptImportOut:
    """Import the job's waiting transcript (replace or append); see the module docstring.

    Into a meeting with redactions only an instance administrator in a browser may import
    (403 ``transcript_redactions_forbidden`` for anyone else, after the 409 confirmations).
    A purge of a redaction ends the meeting's waiting transcripts (``transcript_purged_redactions``).
    """
    _project, meeting = await transcript_access.authorize(db, project_key, number, current_user, request)
    job = await pending_imports.pending_job(db, meeting, job_id, current_user)
    upload = pending_imports.upload_of(
        job, body.mode, force_links=body.force_links, force_redactions=body.force_redactions
    )
    done = await pending_imports.apply(db, meeting, current_user, job, upload, request)
    await db.commit()
    return done
