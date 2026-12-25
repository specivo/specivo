"""How the pages show the speech service: messages for the services' refusal codes, labels, the meeting panel.

Formatting and reads only; every decision is the services'
(``specivo.services.speech``): whether a job may start is
``job_status.kind_refusals`` (the submit's own checks), a waiting transcript
is ``pending_imports.latest_pending`` (with its redaction rule).

The meeting panel (``pages/meetings/_speech_panel.html``) shows, to every
reader of the meeting, the newest job of each kind with its status, and "How
was this transcript made" for a transcript the service made: who asked by
name only as a transcript's history names people
(``meeting_participants.actors_out``),
the service's error text, warnings and models only to people who manage
meetings (as ``job_status.sees_service_details`` does for REST and MCP). To people who
manage meetings it adds Transcribe and Convert when the service would take
them, or the reason it would not, next to the action; a restricted meeting
asks for a confirmation naming the service's host and processing policy.
While a job is open the status part polls (htmx) and stops once none is.
Nothing of the panel shows while the connection is off or the project has
not opted in, unless the meeting already has jobs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from specivo.core.i18n import gettext as _
from specivo.core.i18n import pgettext
from specivo.models.meeting import VISIBILITY_PARTICIPANTS
from specivo.models.speech_job import (
    KIND_CONVERT,
    KIND_TRANSCRIBE,
    OPEN_STATUSES,
    RESULT_DISCARDED,
    RESULT_EXPIRED,
    RESULT_IMPORTED,
    RESULT_PENDING,
    RESULT_STORED,
    STATUS_CANCELLED,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    SpeechJob,
)
from specivo.services import meeting_participants
from specivo.services.speech import job_status, meeting_jobs, pending_imports
from specivo.services.speech.connection import get_connection, service_host

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.meeting import Meeting
    from specivo.models.project import Project
    from specivo.models.user import User

#: Seconds between two polls of an open job's status.
POLL_SECONDS = 4
#: Refusals that mean the feature is off here: the panel offers nothing then.
OFF_CODES = frozenset({meeting_jobs.CODE_NOT_AVAILABLE, meeting_jobs.CODE_NOT_ENABLED})


def refusal_message(code: str | None, fallback: str = "") -> str:
    """The translated sentence for a refusal code of the speech services (*fallback* for an unknown one)."""
    messages = {
        meeting_jobs.CODE_NOT_AVAILABLE: _("No speech service is connected to this instance."),
        meeting_jobs.CODE_NOT_ENABLED: _("This project does not send recordings to the speech service."),
        meeting_jobs.CODE_REMOTE_NOT_ALLOWED: _(
            "The speech service may use remote vendors, which this project does not allow."
        ),
        meeting_jobs.CODE_NO_RECORDING: _("This meeting has no uploaded recording."),
        meeting_jobs.CODE_REDACTED: _(
            "Parts of this meeting's transcript were redacted; its recording still holds them."
        ),
        meeting_jobs.CODE_DOWNLOAD_ONLY: _("The recording could not be checked safely, so it is not sent anywhere."),
        meeting_jobs.CODE_NOT_CHECKED: _("The recording has not been checked, so it is not sent anywhere."),
        meeting_jobs.CODE_CONVERTED: _("The recording already is a playback copy; its original is kept."),
        meeting_jobs.CODE_RESTRICTED: _("Only a participant may send the recording of a restricted meeting."),
        meeting_jobs.CODE_CONFIRM: _("This meeting is restricted: confirm that its recording goes to the service."),
        meeting_jobs.CODE_PERSON_CONFIRMATION: _(
            "A person signed in to the browser must confirm sending a restricted meeting's recording."
        ),
        meeting_jobs.CODE_OPEN: _("A job of this kind is already running for this meeting."),
        "api_key_not_allowed": _("An API key cannot start this; sign in to the browser to do it."),
        "invalid_kind": _("Unknown kind of speech job."),
        "permission_denied": _("You may not manage this meeting."),
    }
    if code in messages:
        return messages[code]
    return fallback or _("The speech service could not take this job. Try again later.")


#: The ``?speech=`` value of a start sent without htmx (a redirect back): the job went out.
SENT = "sent"


def start_message(sent: bool) -> str:
    return _("The recording was sent. Its status below updates by itself.") if sent else ""


def speech_outcome(value: str) -> dict[str, str]:
    """The panel's message after a start sent without htmx: ``?speech=sent`` or the refusal code.

    Only fixed, translated sentences come out of it; an unknown value reads as the general refusal.
    """
    if not value:
        return {}
    if value == SENT:
        return {"notice": start_message(True)}
    return {"error": refusal_message(value)}


def processing_label(processing: str | None) -> str:
    """The service's processing policy in words (from the last capabilities check)."""
    if processing == meeting_jobs.PROCESSING_REMOTE:
        return _("The service may send recordings to remote vendors.")
    if processing == meeting_jobs.PROCESSING_LOCAL:
        return _("The service processes recordings on its own hardware only.")
    return _("The service has not reported its processing policy yet.")


def kind_label(kind: str) -> str:
    return {KIND_TRANSCRIBE: _("Transcription"), KIND_CONVERT: _("Playback copy")}.get(kind, kind)


class JobState(Protocol):
    """What a chip reads of a job: a :class:`SpeechJob` or a row of the admin job list."""

    @property
    def status(self) -> str: ...

    @property
    def result(self) -> str | None: ...


def status_name(status: str) -> str:
    """A job status in words (the admin page's status filter, and the chip of an unfinished job)."""
    return {
        STATUS_QUEUED: _("Waiting to start"),
        STATUS_RUNNING: _("Running"),
        STATUS_SUCCEEDED: _("Done"),
        STATUS_FAILED: _("Failed"),
        STATUS_CANCELLED: _("Cancelled"),
    }.get(status, status)


def status_label(job: JobState) -> str:
    """What the job's chip says: its status, or for a finished job what came back."""
    if job.status == STATUS_SUCCEEDED:
        by_result = {
            RESULT_IMPORTED: _("Transcript imported"),
            RESULT_PENDING: _("Transcript ready"),
            RESULT_EXPIRED: _("Not imported in time"),
            RESULT_STORED: _("Copy stored"),
            RESULT_DISCARDED: _("Copy discarded: the recording changed"),
        }
        return by_result.get(job.result or "", status_name(job.status))
    return status_name(job.status)


def status_tone(job: JobState) -> str:
    """The chip's colour: ``open``, ``ready``, ``done``, ``failed`` or ``quiet``."""
    if job.status in OPEN_STATUSES:
        return "open"
    if job.status == STATUS_SUCCEEDED:
        if job.result == RESULT_PENDING:
            return "ready"
        return "quiet" if job.result in (RESULT_EXPIRED, RESULT_DISCARDED) else "done"
    return "failed" if job.status == STATUS_FAILED else "quiet"


def origin_label(origin: str) -> str:
    return {
        "person": _("a person"),
        "agent": _("an agent"),
        "llm": _("a model run"),
        "rule": _("a rule"),
    }.get(origin, _("unknown"))


@dataclass(slots=True)
class Action:
    """Transcribe or Convert for someone who manages meetings: the button, or why the service would refuse it."""

    kind: str
    label: str
    hint: str
    refusal: str | None
    message: str


@dataclass(slots=True)
class Provenance:
    """ "How was this transcript made": the job that made the meeting's transcript, and who asked for it."""

    job: SpeechJob
    requester: str | None
    on_behalf_of: str | None
    origin: str


@dataclass(slots=True)
class SpeechPanel:
    """The meeting page's speech panel; see the module docstring."""

    shown: bool
    manage: bool
    url: str
    restricted: bool = False
    host: str | None = None
    processing: str = ""
    actions: list[Action] = field(default_factory=list)
    latest: list[SpeechJob] = field(default_factory=list)
    pending: SpeechJob | None = None
    made: Provenance | None = None
    error: str = ""
    notice: str = ""

    @property
    def polling(self) -> bool:
        return any(job.status in OPEN_STATUSES for job in self.latest)


async def _provenance(db: AsyncSession, reader: User, project: Project, job: SpeechJob | None) -> Provenance | None:
    """Who asked for *job* and for whom, as *reader* sees them (``meeting_participants.actors_out``)."""
    if job is None:
        return None
    ids = {uid for uid in (job.created_by_id, job.created_on_behalf_of_id) if uid is not None}
    people = await meeting_participants.actors_out(db, reader, project.id, ids)

    hidden = _("Someone")

    def name(user_id: int | None, fallback: str | None) -> str | None:
        """The name or role; *fallback* for a user the reader may not see (the template words it then)."""
        if user_id is None or user_id not in people:
            return None
        shown = people[user_id].name
        return fallback if shown == hidden else shown

    return Provenance(
        job=job,
        requester=name(job.created_by_id, None),
        # A person's own key names that person as the one acted for: that is the person alone.
        on_behalf_of=None
        if job.created_on_behalf_of_id == job.created_by_id
        else name(job.created_on_behalf_of_id, _("someone")),
        origin=origin_label(job.origin),
    )


def _actions(refusals: dict[str, str | None]) -> list[Action]:
    actions = []
    for kind, label, hint in (
        (KIND_TRANSCRIBE, _("Transcribe"), _("Send the recording for a transcript.")),
        (KIND_CONVERT, pgettext("speech job", "Convert"), _("Make a playback copy every browser plays.")),
    ):
        code = refusals.get(kind)
        if code == meeting_jobs.CODE_OPEN:
            continue  # the job's chip shows it running
        actions.append(Action(kind, label, hint, code, refusal_message(code) if code else ""))
    return actions


async def speech_panel(
    db: AsyncSession,
    user: User,
    project: Project,
    meeting: Meeting,
    url: str,
    *,
    manage: bool,
    error: str = "",
    notice: str = "",
) -> SpeechPanel:
    """The panel for *user* (who may open *meeting*); *error* or *notice* says how a start just went."""
    # The per-kind checks only for who gets the actions; a reader needs to know the service is on.
    refusals = await job_status.kind_refusals(db, project, meeting, user) if manage else {}
    switched_on = (
        not any(code in OFF_CODES for code in refusals.values())
        if manage
        else await meeting_jobs.switched_on(db, project)
    )
    jobs = await job_status.jobs_of(db, meeting)
    if not switched_on and not jobs and not error:
        return SpeechPanel(shown=False, manage=manage, url=url)
    connection = await get_connection(db)
    panel = SpeechPanel(
        shown=True,
        manage=manage,
        url=url,
        restricted=meeting.visibility == VISIBILITY_PARTICIPANTS,
        # The host only for who may start a job (its confirmation names it), like the REST availability.
        host=service_host(connection.base_url) if manage and connection is not None else None,
        processing=processing_label(meeting_jobs.processing_of(connection)),
        latest=list(job_status.latest_by_kind(jobs).values()),
        made=await _provenance(db, user, project, job_status.transcript_maker(jobs)),
        error=error,
        notice=notice,
    )
    if manage:
        panel.actions = _actions(refusals) if switched_on else []
        panel.pending = await pending_imports.latest_pending(db, meeting, user)
    return panel


def panel_context(panel: SpeechPanel) -> dict[str, Any]:
    """What ``_speech_panel.html`` reads, besides the meeting page's own context."""
    return {
        "speech": panel,
        "speech_pending": panel.pending,
        "speech_status": status_label,
        "speech_tone": status_tone,
        "speech_kind": kind_label,
        "speech_poll_seconds": POLL_SECONDS,
    }
