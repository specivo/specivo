"""Start a speech job for a meeting's recording: the checks that decide whether it may leave the instance.

Nothing leaves without every switch (wiki ``speech-service-integration-design``,
sections 3 and 4). :func:`refusal` checks, in this order, and the first one
that fails is the answer; nothing is sent then:

1. **The instance connection** is on, with a key (409 ``speech_not_available``).
2. **The project opted in** (``speech.enabled``; 409 ``speech_not_enabled``).
3. **Remote vendors:** when the service's processing policy (the last
   capabilities snapshot) allows remote engines, the project must allow them
   too (409 ``remote_not_allowed``); a local-only policy ignores the setting.
4. **A recording** uploaded to the meeting (409 ``no_recording``; a link to a
   recording elsewhere is never fetched).
5. **No redactions:** the recording still holds the words a redaction hid
   (409 ``redacted_meeting``); nor a recording kept download only because its
   probe crashed ffprobe (409 ``media_download_only``): it is not sent anywhere.
6. **Restricted meetings** (participants only): never automatic; by hand only
   for a user participant (for an agent: the person it works for) or an
   instance administrator (403 ``restricted_meeting``), and only with
   ``confirm_restricted`` (409 ``confirmation_required``, whose details name
   the service host and the processing policy).
7. **One open job per meeting and kind** (409 ``speech_job_open``; a partial
   unique index holds it against a race).

Before that, :func:`submit` runs the meetings write checks: ``manage_meetings``
on a meeting the caller may open, the "on behalf of" guard (an agent and the
person it works for both need it, ``meeting_access.guard``) and the same check
again under the meeting's row lock. The job row records who asked and for whom
(provenance), the options sent, and a random ``client_ref``: the only thing the
service learns besides the bytes, which go with a generic file name. The upload
itself runs in a task after the commit (``job_runner.send``); the audit row
``speech_job_submitted`` says the recording leaves the instance, with its size,
duration and the service's host.

:func:`auto_transcribe` is the upload hook: with ``speech.auto_transcribe`` it
starts a transcription for a meeting that is not restricted, as the uploader,
and never refuses the upload (a refusal is logged).
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import exists, select
from sqlalchemy.exc import IntegrityError

from specivo.conversations import api as conversations
from specivo.core.after_commit import AfterCommitQueue
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.models.attachment import Attachment
from specivo.models.meeting import VISIBILITY_PARTICIPANTS, MeetingParticipant
from specivo.models.speech_job import (
    CLIENT_REF_MAX,
    DELIVERY_POLL,
    DELIVERY_WEBHOOK,
    KIND_CONVERT,
    KIND_TRANSCRIBE,
    OPEN_STATUSES,
    STATUS_QUEUED,
    SpeechJob,
)
from specivo.schemas.speech_jobs import SpeechProjectSettings
from specivo.services import acting_principal
from specivo.services.api_key_scope import is_global_admin
from specivo.services.meeting_access import guard, recheck_under_lock
from specivo.services.meeting_media_access import download_only
from specivo.services.meeting_service import principal_details
from specivo.services.permission_service import Permission
from specivo.services.provenance import stamp
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService
from specivo.services.speech.connection import get_connection, service_host
from specivo.services.speech.project_settings import settings_of

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.project import Project
    from specivo.models.speech_connection import SpeechConnection
    from specivo.models.user import User

logger = logging.getLogger(__name__)

SUBMITTABLE_KINDS: tuple[str, ...] = (KIND_TRANSCRIBE, KIND_CONVERT)

CODE_NOT_AVAILABLE = "speech_not_available"
CODE_NOT_ENABLED = "speech_not_enabled"
CODE_REMOTE_NOT_ALLOWED = "remote_not_allowed"
CODE_NO_RECORDING = "no_recording"
CODE_REDACTED = "redacted_meeting"
CODE_RESTRICTED = "restricted_meeting"
CODE_CONFIRM = "confirmation_required"
CODE_OPEN = "speech_job_open"
CODE_DOWNLOAD_ONLY = "media_download_only"
CODE_NOT_CHECKED = "media_not_checked"
CODE_CONVERTED = "already_converted"
CODE_PERSON_CONFIRMATION = "person_confirmation_required"
#: Probe states a recording may be sent in: checked, or still being checked (the send waits for it).
SENDABLE_PROBE_STATES = frozenset({"ok", "pending"})

PROCESSING_LOCAL = "local"
PROCESSING_REMOTE = "remote_allowed"
#: The note on a job polled because the webhook mode has no registered endpoint (the key lacks the scope?).
NOTE_WEBHOOK_UNAVAILABLE = "webhook_unavailable"

_audit = SecurityAuditService()


def _send_committed(job_ids: list[int]) -> None:
    from specivo.services.speech.job_runner import queue_send

    queue_send(job_ids)


#: Jobs to upload once the transaction that created them commits.
_to_send: AfterCommitQueue[int] = AfterCommitQueue("specivo.speech.jobs_to_send", _send_committed)


def remote_allowed(capabilities: dict[str, Any] | None) -> bool:
    """Whether the service's processing policy (a capabilities snapshot) lets audio go to remote vendors."""
    caps = capabilities or {}
    features = caps.get("features")
    models = caps.get("models")
    if isinstance(features, dict) and features.get("remote_engines"):
        return True
    return isinstance(models, list) and any(isinstance(m, dict) and m.get("location") == "remote" for m in models)


def processing_of(connection: SpeechConnection | None) -> str | None:
    if connection is None or connection.capabilities is None:
        return None
    return PROCESSING_REMOTE if remote_allowed(connection.capabilities) else PROCESSING_LOCAL


def _refused(code: str, message: str, status: int = 409, details: dict[str, Any] | None = None) -> AppError:
    return AppError(code=code, message=message, status_code=status, details=details)


@dataclass(slots=True)
class Plan:
    """What a submit would send, once every check passed."""

    connection: SpeechConnection
    settings: SpeechProjectSettings
    attachment: Attachment


def _person_id(actor: User) -> int:
    """The person a request acts for: an agent's person, else the caller."""
    principal = acting_principal.principal_for(actor.id)
    if principal is not None and principal.acts_for_someone_else and principal.on_behalf_of_id is not None:
        return principal.on_behalf_of_id
    return actor.id


async def is_participant(session: AsyncSession, meeting_id: int, user_id: int) -> bool:
    query = select(exists().where(MeetingParticipant.meeting_id == meeting_id, MeetingParticipant.user_id == user_id))
    return bool(await session.scalar(query))


def usable(connection: SpeechConnection | None) -> bool:
    """Whether the instance connection is on, with a key: the first switch of every job."""
    return connection is not None and connection.enabled and connection.api_key_encrypted is not None


async def switched_on(session: AsyncSession, project: Project) -> bool:
    """Whether the instance connection and the project's setting are both on (the first two checks of a job)."""
    return (await _switches(session, project))[2] is None


async def _switches(
    session: AsyncSession, project: Project
) -> tuple[SpeechConnection | None, SpeechProjectSettings, AppError | None]:
    connection = await get_connection(session)
    settings = settings_of(project)
    if not usable(connection):
        return connection, settings, _refused(CODE_NOT_AVAILABLE, _("No speech service is connected to this instance."))
    if not settings.enabled:
        return (
            connection,
            settings,
            _refused(CODE_NOT_ENABLED, _("This project does not send recordings to the speech service.")),
        )
    if remote_allowed(connection.capabilities if connection else None) and not settings.allow_remote_vendors:
        message = _("The speech service may use remote vendors, which this project does not allow.")
        return connection, settings, _refused(CODE_REMOTE_NOT_ALLOWED, message)
    return connection, settings, None


async def _media_refusal(
    session: AsyncSession, meeting: Meeting, kind: str
) -> tuple[Attachment | None, AppError | None]:
    attachment = await session.get(Attachment, meeting.media_attachment_id) if meeting.media_attachment_id else None
    if attachment is None:
        return None, _refused(CODE_NO_RECORDING, _("This meeting has no uploaded recording."))
    if await conversations.withholds_recording(session, meeting.conversation_id):
        message = _("Parts of this meeting's transcript were redacted; its recording still holds them.")
        return attachment, _refused(CODE_REDACTED, message)
    if download_only(meeting):
        message = _("The recording could not be checked safely, so it is not sent anywhere.")
        return attachment, _refused(CODE_DOWNLOAD_ONLY, message)
    if meeting.media_probe_status not in SENDABLE_PROBE_STATES:
        message = _("The recording has not been checked, so it is not sent anywhere.")
        return attachment, _refused(CODE_NOT_CHECKED, message)
    if kind == KIND_CONVERT and meeting.media_original_attachment_id is not None:
        message = _("The recording already is a playback copy; its original is kept.")
        return attachment, _refused(CODE_CONVERTED, message)
    return attachment, None


async def _restricted_refusal(
    session: AsyncSession,
    meeting: Meeting,
    actor: User,
    connection: SpeechConnection,
    *,
    confirm: bool,
    automatic: bool,
) -> AppError | None:
    if meeting.visibility != VISIBILITY_PARTICIPANTS:
        return None
    if automatic:
        return _refused(CODE_RESTRICTED, _("A restricted meeting is never sent automatically."))
    if not is_global_admin(actor) and not await is_participant(session, meeting.id, _person_id(actor)):
        message = _("Only a participant may send the recording of a restricted meeting.")
        return _refused(CODE_RESTRICTED, message, 403)
    if actor.is_service_account or acting_principal.through_key_or_token(actor.id):
        # The confirmation is a person's, in the browser: no agent, API key or login token gives it.
        message = _("A person signed in to the browser must confirm sending a restricted meeting's recording.")
        return _refused(CODE_PERSON_CONFIRMATION, message, 403)
    if confirm:
        return None
    details = {"service_host": service_host(connection.base_url), "processing": processing_of(connection)}
    message = _("This meeting is restricted: confirm that its recording goes to %(host)s.") % {
        "host": details["service_host"]
    }
    return _refused(CODE_CONFIRM, message, details=details)


async def _open_job(session: AsyncSession, meeting_id: int, kind: str) -> SpeechJob | None:
    query = select(SpeechJob).where(
        SpeechJob.meeting_id == meeting_id, SpeechJob.kind == kind, SpeechJob.status.in_(OPEN_STATUSES)
    )
    return await session.scalar(query.limit(1))


async def refusal(
    session: AsyncSession,
    project: Project,
    meeting: Meeting,
    actor: User,
    kind: str,
    *,
    confirm: bool = False,
    automatic: bool = False,
) -> tuple[Plan | None, AppError | None]:
    """The plan of a job, or the first refusal (see the module docstring); nothing is written."""
    connection, settings, error = await _switches(session, project)
    if error is not None or connection is None:
        return None, error
    attachment, error = await _media_refusal(session, meeting, kind)
    if error is not None or attachment is None:
        return None, error
    error = await _restricted_refusal(session, meeting, actor, connection, confirm=confirm, automatic=automatic)
    if error is not None:
        return None, error
    if await _open_job(session, meeting.id, kind) is not None:
        return None, _refused(CODE_OPEN, _("A job of this kind is already running for this meeting."))
    return Plan(connection, settings, attachment), None


def _options(kind: str, settings: SpeechProjectSettings, connection: SpeechConnection) -> dict[str, Any]:
    processing = "any" if settings.allow_remote_vendors and remote_allowed(connection.capabilities) else "local"
    if kind == KIND_CONVERT:
        return {"playback_copy": settings.playback_copy}
    return {"language": settings.language, "diarization": settings.diarization, "processing": processing}


def delivery_of(connection: SpeechConnection) -> tuple[str, str | None]:
    """How results come back: ``webhook`` when an endpoint is registered; else ``poll``, with a note why."""
    if connection.receiver_mode != DELIVERY_WEBHOOK:
        return DELIVERY_POLL, None
    if connection.webhook_endpoint_id and connection.webhook_secret_encrypted:
        return DELIVERY_WEBHOOK, None
    return DELIVERY_POLL, NOTE_WEBHOOK_UNAVAILABLE


def new_client_ref() -> str:
    """An opaque random token, all the service learns about the meeting."""
    return secrets.token_urlsafe(24)[:CLIENT_REF_MAX]


async def _create(
    session: AsyncSession,
    meeting: Meeting,
    actor: User,
    kind: str,
    plan: Plan,
    *,
    automatic: bool,
    request: Any,
    confirmed: bool = False,
) -> SpeechJob:
    delivery, note = delivery_of(plan.connection)
    columns = stamp(actor).columns()
    columns["created_by_id"] = actor.id  # whoever asked is known, whatever the channel
    job = SpeechJob(
        project_id=meeting.project_id,
        meeting_id=meeting.id,
        kind=kind,
        status=STATUS_QUEUED,
        client_ref=new_client_ref(),
        attachment_id=plan.attachment.id,
        media_size_bytes=plan.attachment.filesize,
        media_duration_ms=meeting.media_duration_ms,
        options=_options(kind, plan.settings, plan.connection),
        delivery=delivery,
        delivery_note=note,
        submitted_via_key=columns.get("created_via_api_key_id") is not None,
        automatic=automatic,
        confirmed_restricted=confirmed,
        submitted_at=utcnow(),
        **columns,
    )
    try:
        async with session.begin_nested():
            session.add(job)
            await session.flush()
    except IntegrityError:
        raise _refused(CODE_OPEN, _("A job of this kind is already running for this meeting.")) from None
    details = {
        "kind": kind,
        "job_id": job.id,
        "number": meeting.number,
        "media_sent_external": True,
        "size_bytes": job.media_size_bytes,
        "duration_ms": job.media_duration_ms,
        "service_host": service_host(plan.connection.base_url),
        "automatic": automatic,
        **principal_details(actor),
    }
    await _audit.log_event(
        session,
        AuditEvent.SPEECH_JOB_SUBMITTED,
        user_id=actor.id,
        resource_type="meeting",
        resource_id=meeting.id,
        project_id=meeting.project_id,
        details=details,
        request=request,
    )
    _to_send.append(session, job.id)
    return job


async def submit(
    session: AsyncSession,
    project: Project,
    meeting: Meeting,
    actor: User,
    kind: str,
    *,
    confirm_restricted: bool = False,
    request: Request | None = None,
) -> SpeechJob:
    """Start a ``transcribe`` or ``convert`` job for *meeting*'s recording; see the module docstring."""
    if kind not in SUBMITTABLE_KINDS:
        raise _refused("invalid_kind", _("Unknown kind of speech job."), 422)
    await guard(session, actor, Permission.MANAGE_MEETINGS, project.id, meeting=meeting)
    await recheck_under_lock(session, actor, Permission.MANAGE_MEETINGS, meeting)
    plan, error = await refusal(session, project, meeting, actor, kind, confirm=confirm_restricted)
    if error is not None or plan is None:
        raise error or _refused(CODE_NOT_AVAILABLE, _("No speech service is connected to this instance."))
    confirmed = confirm_restricted and meeting.visibility == VISIBILITY_PARTICIPANTS
    return await _create(session, meeting, actor, kind, plan, automatic=False, request=request, confirmed=confirmed)


async def auto_transcribe(
    session: AsyncSession, project: Project, meeting: Meeting, actor: User, request: Request | None = None
) -> SpeechJob | None:
    """With ``speech.auto_transcribe``, start a transcription of a recording just uploaded; never raises a refusal.

    The caller (the upload) already holds the meeting's lock and checked the
    uploader's rights; a restricted meeting is never sent.
    """
    if not settings_of(project).auto_transcribe:
        return None
    plan, error = await refusal(session, project, meeting, actor, KIND_TRANSCRIBE, automatic=True)
    if error is not None or plan is None:
        logger.info("Speech auto transcription of meeting %d not started: %s", meeting.id, error.code if error else "")
        return None
    try:
        return await _create(session, meeting, actor, KIND_TRANSCRIBE, plan, automatic=True, request=request)
    except AppError as exc:
        logger.info("Speech auto transcription of meeting %d not started: %s", meeting.id, exc.code)
        return None


def pending_sends(session: AsyncSession) -> list[int]:
    """The jobs the session's transaction will upload when it commits (tests)."""
    return _to_send.pending(session)
