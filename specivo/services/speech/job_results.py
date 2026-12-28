"""What a succeeded speech job brings back, and where it goes.

**A transcription.** The canonical JSON is fetched (``GET /v1/transcripts/{id}``),
bounded by ``TRANSCRIPT_MAX_BYTES`` and parsed with the ``speech-transcript``
parser (``conversations.parse_speech_transcript``): its warnings and the models
its stages named are kept on the job ("how was this transcript made"). Then:

- the meeting has **no passages**: the transcript is imported at once, as
  whoever asked (an agent with its key, for the person it worked for), through
  the import every transcript takes (``TranscriptService.import_``): the whole
  access check runs again under the meeting's lock, the passages are "not
  verified", their text origin is ``transcription`` and the import's history row
  names the requester, its key and the person acted for. Labels are kept for
  the speaker mapping;
- the meeting **has passages**, or the requester may no longer manage the
  meeting (a refused import): the transcript waits on the job as a **pending
  import** for seven days (``pending_imports``), shown with the usual preview;
  someone who may manage the meeting imports it (replace or append);
- the meeting has **redactions**: the transcript holds what they hide, so it
  is not kept for anyone (``discarded``); and when one of them was **purged**
  the job ends ``failed`` with ``transcript_purged_redactions`` instead
  (``pending_imports.end_purged_job``): no import may bring purged words back,
  and the job says why.

**A conversion.** The playback copy is fetched and stored as the meeting's
recording (``playback_copy``).

Either way the job ends ``succeeded`` with its ``result``, audited as
``speech_job_succeeded`` (and ``speech_result_imported`` for an import), and
whoever asked is told. A result that cannot be fetched or used fails the job.
The database transaction ends before every call to the service.
"""

from __future__ import annotations

import contextlib
import json
import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from specivo.conversations import api as conversations
from specivo.core import secret_box
from specivo.core.constants import TRANSCRIPT_MAX_BYTES
from specivo.core.exceptions import AppError
from specivo.core.utils import utcnow
from specivo.models.meeting import Meeting
from specivo.models.speech_job import (
    KIND_CONVERT,
    RESULT_DISCARDED,
    RESULT_IMPORTED,
    RESULT_PENDING,
    RESULT_STORED,
    STATUS_SUCCEEDED,
    SpeechJob,
)
from specivo.services import transcript_access
from specivo.services.meeting_access import lock_meeting
from specivo.services.security_audit_service import AuditEvent
from specivo.services.speech import job_runner, pending_imports, playback_copy
from specivo.services.speech.client import SpeechError
from specivo.services.speech.connection import get_connection, make_client, read_api_key
from specivo.services.speech.requester import as_requester

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.services.meeting_media_upload import ReceivedMedia

logger = logging.getLogger(__name__)

#: How long a transcript waits for an import.
PENDING_DAYS = 7
#: Service warnings and model lines kept on a job.
_KEPT_LINES = 20
_LINE_MAX = 300
_SPEECH_WARNING = "speech_warning"
_SPEECH_MODEL = "speech_model"


def _result(resource: dict[str, Any]) -> dict[str, Any]:
    result = resource.get("result")
    return result if isinstance(result, dict) else {}


async def _client_args(session: AsyncSession) -> tuple[str, str] | None:
    connection = await get_connection(session)
    if connection is None:
        return None
    try:
        key = read_api_key(connection)
    except secret_box.SecretUnreadableError:
        return None
    return (connection.base_url, key) if key else None


async def _relock(session: AsyncSession, job_id: int) -> SpeechJob | None:
    job = await session.scalar(
        select(SpeechJob).where(SpeechJob.id == job_id).with_for_update().execution_options(populate_existing=True)
    )
    return job if job is not None and job.is_open else None


async def take_success(session: AsyncSession, job: SpeechJob, resource: dict[str, Any]) -> str:
    """Fetch and use the result of *job* (locked, open); the job's result, or its failure code."""
    job_id = job.id
    args = await _client_args(session)
    await session.commit()  # no lock or transaction is held while the result comes
    if args is None:
        return await _fail(session, job_id, "speech_not_available", "The speech service's key cannot be read.")
    if not _result(resource) and isinstance(resource.get("id"), str):
        try:  # an event without the job's result: read the job
            async with make_client(*args) as client:
                resource = await client.get_job(resource["id"])
        except (SpeechError, ValueError) as exc:
            return await _fail(session, job_id, f"result_{getattr(exc, 'code', 'invalid')}", str(exc))
    if job.kind == KIND_CONVERT:
        return await _take_conversion(session, job_id, resource, args)
    return await _take_transcription(session, job_id, resource, args)


async def _fail(session: AsyncSession, job_id: int, code: str, message: str) -> str:
    job = await _relock(session, job_id)
    if job is not None:
        await job_runner.fail(session, job, code, message)
    await session.commit()
    return code


def _lines(result: Any, code: str) -> list[str]:
    found = [w.message[:_LINE_MAX] for w in result.warnings if w.code == code and w.message]
    return found[:_KEPT_LINES]


async def _finish(session: AsyncSession, job: SpeechJob, meeting: Meeting, result: str, change: str) -> None:
    job.status = STATUS_SUCCEEDED
    job.result = result
    job.finished_at = utcnow()
    job.cleanup_status = "pending"
    await session.flush()
    await job_runner.audit(session, AuditEvent.SPEECH_JOB_SUCCEEDED, job, meeting, result=result)
    if result != RESULT_DISCARDED:
        await job_runner.notify(session, job, meeting, change)


# ---------------------------------------------------------------------------
# Transcriptions
# ---------------------------------------------------------------------------


async def _fetch_transcript(args: tuple[str, str], transcript_id: str) -> bytes:
    async with make_client(*args) as client:
        document = await client.get_transcript(transcript_id)
    return json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode()


async def _keep_pending(session: AsyncSession, job_id: int, meeting: Meeting, content: bytes) -> str:
    """Keep the transcript for an import by hand (seven days).

    The meeting's lock comes first, then the job's (the order of a purge, whose
    hook ends the waiting transcripts): a redaction or purge then either
    committed before the checks below or waits for this commit and finds the
    transcript waiting.
    """
    with contextlib.suppress(AppError):  # deleted meanwhile: the job is failed below or by the sweep
        await lock_meeting(session, meeting)
    job = await _relock(session, job_id)
    if job is None:
        await session.commit()
        return "already_final"
    meeting = await job_runner.meeting_of(session, job) or meeting
    if await conversations.has_purged_redactions(session, meeting.conversation_id):
        return await _refuse_purged(session, job, meeting)
    if await conversations.has_redactions(session, meeting.conversation_id):
        # Redacted while the import was tried (it was refused for that): the words are not kept for anyone.
        await _finish(session, job, meeting, RESULT_DISCARDED, "speech_transcript")
        await session.commit()
        return RESULT_DISCARDED
    job.result = RESULT_PENDING
    job.pending_content = content
    job.pending_expires_at = utcnow() + timedelta(days=PENDING_DAYS)
    await _finish(session, job, meeting, RESULT_PENDING, "speech_transcript")
    await session.commit()
    return RESULT_PENDING


async def _refuse_purged(session: AsyncSession, job: SpeechJob, meeting: Meeting) -> str:
    """End *job* (locked) with ``transcript_purged_redactions``: its transcript is not kept."""
    job.cleanup_status = "pending"  # the service still holds the job and its transcript
    await pending_imports.end_purged_job(session, job, meeting)
    await session.commit()
    return pending_imports.CODE_PURGED


async def _fetched(args: tuple[str, str], resource: dict[str, Any]) -> tuple[str, bytes, Any] | tuple[str, str]:
    """The transcript's id, bytes and parse; or the code and message of why it cannot be taken."""
    transcript_id = _result(resource).get("transcript_id")
    if not isinstance(transcript_id, str):
        return "no_transcript", "The service named no transcript."
    try:
        content = await _fetch_transcript(args, transcript_id)
    except (SpeechError, ValueError) as exc:
        return f"result_{getattr(exc, 'code', 'invalid')}", "The transcript could not be fetched."
    if len(content) > TRANSCRIPT_MAX_BYTES:
        return "transcript_too_large", "The transcript is larger than Specivo imports."
    parsed = conversations.parse_speech_transcript(json.loads(content))
    if not parsed.ok:
        return "transcript_invalid", "The service's transcript cannot be imported."
    return transcript_id, content, parsed


async def _take_transcription(
    session: AsyncSession, job_id: int, resource: dict[str, Any], args: tuple[str, str]
) -> str:
    fetched = await _fetched(args, resource)
    if len(fetched) == 2:
        return await _fail(session, job_id, *fetched)
    transcript_id, content, parsed = fetched
    job = await _relock(session, job_id)
    if job is None:
        await session.commit()
        return "already_final"
    job.transcript_id = transcript_id[:100]
    job.warnings = _lines(parsed, _SPEECH_WARNING)
    job.models = _lines(parsed, _SPEECH_MODEL)
    meeting = await job_runner.meeting_of(session, job)
    if meeting is None:
        await job_runner.fail(session, job, "meeting_deleted", "The meeting was deleted.")
        await session.commit()
        return "meeting_gone"
    if await conversations.has_purged_redactions(session, meeting.conversation_id):
        return await _refuse_purged(session, job, meeting)
    too_old = await conversations.retention.too_old_to_import(session, meeting.conversation_id)
    if too_old or await conversations.has_redactions(session, meeting.conversation_id):
        # The service's transcript holds the words a redaction hides, or that expired: it is not kept for anyone.
        await _finish(session, job, meeting, RESULT_DISCARDED, "speech_transcript")
        await session.commit()
        return RESULT_DISCARDED
    imported = await _import_directly(session, job, meeting, content)
    if imported is None:
        return await _keep_pending(session, job_id, meeting, content)
    await _finish(session, job, meeting, RESULT_IMPORTED, "speech_transcript")
    await job_runner.audit(
        session, AuditEvent.SPEECH_RESULT_IMPORTED, job, meeting, mode="append", imported=imported, automatic=True
    )
    await session.commit()
    return RESULT_IMPORTED


async def _import_directly(session: AsyncSession, job: SpeechJob, meeting: Meeting, content: bytes) -> int | None:
    """Import *content* as the requester when the meeting has no passages; how many passages, or None (pending)."""
    conversation = await conversations.get(session, meeting.conversation_id)
    if await conversations.TranscriptService().count(session, conversation) > 0:
        return None
    job_id = job.id
    # An append into an empty transcript: should passages arrive meanwhile, nothing of theirs is replaced.
    upload = conversations.TranscriptUpload(
        content=content, filename="transcript.json", format="speech-transcript", mode="append"
    )
    try:
        async with as_requester(session, job) as requester:
            if requester is None:
                return None
            done = await conversations.TranscriptService().import_(session, conversation, requester, upload)
    except AppError as exc:
        await session.rollback()
        logger.info("Speech job %d: transcript kept for an import (%s)", job_id, exc.code)
        return None
    job = await _relock(session, job_id) or await session.get(SpeechJob, job_id, populate_existing=True) or job
    job.imported_at = utcnow()
    return done.imported


# ---------------------------------------------------------------------------
# Conversions
# ---------------------------------------------------------------------------


async def _take_conversion(session: AsyncSession, job_id: int, resource: dict[str, Any], args: tuple[str, str]) -> str:
    outputs = _result(resource).get("output_file_ids")
    output = outputs[0] if isinstance(outputs, list) and outputs and isinstance(outputs[0], str) else None
    if output is None:
        return await _fail(session, job_id, "no_output", "The service named no playback copy.")
    try:
        async with make_client(*args) as client:
            received = await playback_copy.fetch(client, output)
    except (SpeechError, ValueError, OSError) as exc:
        return await _fail(session, job_id, f"result_{getattr(exc, 'code', 'invalid')}", str(exc))
    except AppError as exc:
        return await _fail(session, job_id, exc.code, exc.message)
    try:
        return await _store_copy(session, job_id, output, received)
    except BaseException:
        received.discard()
        raise


async def _store_copy(session: AsyncSession, job_id: int, output: str, received: ReceivedMedia) -> str:
    """Store the copy as the requester, after the upload's access check again under the meeting's lock.

    A requester who can no longer act, or may no longer manage the meeting, drops the copy (``discarded``).
    """
    job = await _relock(session, job_id)
    meeting = await job_runner.meeting_of(session, job) if job is not None else None
    if job is None or meeting is None:
        received.discard()
        await session.commit()
        return "already_final"
    job.output_file_id = output[:100]
    try:
        stored = await _store_as_requester(session, job, meeting, received)
    except AppError as exc:
        await session.rollback()
        received.discard()
        return await _fail(session, job_id, exc.code, exc.message)
    if not stored:
        received.discard()
        relocked = await _relock(session, job_id)
        if relocked is None:
            await session.commit()
            return "already_final"
        job = relocked
        meeting = await job_runner.meeting_of(session, job) or meeting
        job.output_file_id = output[:100]
    await _finish(session, job, meeting, RESULT_STORED if stored else RESULT_DISCARDED, "speech_playback")
    await session.commit()
    return job.result or RESULT_DISCARDED


async def _store_as_requester(session: AsyncSession, job: SpeechJob, meeting: Meeting, received: ReceivedMedia) -> bool:
    """Whether the copy was stored; a refusal of access drops it (False), any other refusal raises."""
    job_id = job.id  # a rollback below expires the row
    async with as_requester(session, job) as requester:
        if requester is None:
            return False
        try:
            await lock_meeting(session, meeting)
            meeting = await transcript_access.recheck(session, meeting.project_id, meeting.number, requester)
        except AppError as exc:
            if exc.status_code not in (401, 403, 404):
                raise
            await session.rollback()
            logger.info("Speech job %d: playback copy dropped (%s)", job_id, exc.code)
            return False
        return await playback_copy.store(session, job, meeting, received, requester)
