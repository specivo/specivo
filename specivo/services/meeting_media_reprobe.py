"""Probe again the recordings whose metadata probe ended for good: the administrator's "probe again".

The hourly sweep (``meeting_media_probe.due_for_probe``) retries failures
that may pass up to ``MAX_ATTEMPTS`` times; after that a recording stays
``failed: gave_up`` or ``unavailable``, even once an operator fixed the cause
(installed ffprobe, fixed a mount, started the media worker). This resets
such recordings: state ``pending`` with no attempts and no stored error, and
their probe queued through the same path an upload uses
(``meeting_media_probe.queue_on_commit``, after the commit).

Two scopes (:class:`ReprobeScope`):

- **All** (:data:`SCOPE_ALL`): every recording a fix can change,
  ``failed: gave_up`` and every ``unavailable`` reason. Never another
  ``failed`` code: ``unreadable`` is the file's own verdict, and
  ``ffprobe_crashed`` is a suspected attack on the decoder. Nor a recording
  that crashed ffprobe once and still carries the download-only mark (it
  was probed again one by one and then gave up or found no ffprobe): only
  someone choosing that meeting sends it to ffprobe again.
- **One meeting** (:data:`SCOPE_MEETING`): its recording in any final
  ``failed`` or ``unavailable`` state, ``unreadable`` and ``ffprobe_crashed``
  included. A crashed recording keeps the download-only mark
  (``MEDIA_PROBE_KEPT_DOWNLOAD_ONLY``) until a probe succeeds, so it is
  never played inline meanwhile (``meeting_media_access.download_only``).
  An upload whose stored verdict discarded it elsewhere (``unreadable``,
  ``no_media_streams``, ``no_audio_stream`` on a row that still holds its
  file) is deleted if the new probe says the same, as on upload.

A recording already ``pending`` (queued or running) is left alone, so asking
twice queues nothing twice. A recording whose upload was discarded has no
file and is never in scope. At most :data:`~specivo.services.meeting_media_probe.SWEEP_BATCH`
probes are queued at once, so a large instance does not flood the media
queue. Those get ``queued_at`` now, so the sweep does not queue them a
second time while they wait for a worker; the rest stay ``pending`` without
it, which the hourly sweep treats as lost and queues, a batch per run.

Each request writes one ``meeting_media_reprobe_requested`` audit row with
the scope, how many were reset (``count``) and queued now (``queued``), and
for one meeting its id and number; the actor is the administrator, or none
with ``cli`` for the command line. The caller commits.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import Integer, and_, case, func, literal, null, or_, select, true, update
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.constants import MEDIA_PROBE_KEPT_DOWNLOAD_ONLY
from specivo.core.utils import utcnow
from specivo.models.meeting import Meeting
from specivo.services.meeting_media_access import DOWNLOAD_ONLY_ERRORS
from specivo.services.meeting_media_probe import PENDING, SWEEP_BATCH, kept_download_only, queue_on_commit

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User

SCOPE_ALL: Literal["all"] = "all"
SCOPE_MEETING: Literal["meeting"] = "meeting"
#: The final states: a probe that ended without data and is not retried any more.
FINAL_STATES: tuple[str, ...] = ("failed", "unavailable")
#: The one ``failed`` code the bulk scope takes: the sweep gave up on a failure that may pass.
BULK_FAILED_CODES: tuple[str, ...] = ("gave_up",)


@dataclass(frozen=True, slots=True)
class ReprobeScope:
    """What to probe again: every recording a fix can change, or the recording of *meeting*."""

    meeting: Meeting | None = None

    @property
    def name(self) -> Literal["all", "meeting"]:
        return SCOPE_ALL if self.meeting is None else SCOPE_MEETING


@dataclass(frozen=True, slots=True)
class ReprobeResult:
    """How many recordings were reset to ``pending`` (*count*) and how many of them were queued now."""

    count: int
    queued: int


def _error_code() -> ColumnElement[str]:
    return func.split_part(Meeting.media_probe["error"].astext, ":", 1)


def _final() -> ColumnElement[bool]:
    return and_(Meeting.media_attachment_id.is_not(None), Meeting.media_probe_status.in_(FINAL_STATES))


def bulk_scope() -> ColumnElement[bool]:
    """The recordings the bulk "probe again" takes: ``failed: gave_up`` and every ``unavailable`` reason."""
    return and_(
        _final(),
        or_(Meeting.media_probe_status == "unavailable", _error_code().in_(BULK_FAILED_CODES)),
        kept_download_only().is_(False),
    )


def can_reprobe(meeting: Meeting) -> bool:
    """Whether the one-meeting "probe again" applies: an uploaded recording in a final failed or unavailable state."""
    return meeting.media_attachment_id is not None and meeting.media_probe_status in FINAL_STATES


async def count_bulk(session: AsyncSession) -> int:
    """How many recordings the bulk "probe again" would take now (the dashboard shows it)."""
    return int(await session.scalar(select(func.count()).select_from(Meeting).where(bulk_scope())) or 0)


def _reset_state() -> ColumnElement[Any]:
    """``{"attempts": 0}``, plus the download-only mark for a crashed recording (or one that already had it)."""
    kept = or_(_error_code().in_(tuple(DOWNLOAD_ONLY_ERRORS)), kept_download_only())
    return func.jsonb_strip_nulls(
        func.jsonb_build_object(
            "attempts",
            literal(0, Integer),
            MEDIA_PROBE_KEPT_DOWNLOAD_ONLY,
            case((kept, true()), else_=null()),
        )
    )


async def _reset(session: AsyncSession, where: ColumnElement[bool]) -> list[tuple[int, int]]:
    """Set the recordings *where* selects to ``pending`` with no attempts; their ``(meeting_id, attachment_id)``."""
    rows = await session.execute(
        update(Meeting)
        .where(where)
        .values(
            media_probe_status=PENDING,
            media_duration_ms=None,
            media_playable=None,
            media_probe=_reset_state(),
        )
        .returning(Meeting.id, Meeting.media_attachment_id)
        .execution_options(synchronize_session=False)
    )
    return sorted((meeting_id, attachment_id) for meeting_id, attachment_id in rows.all() if attachment_id)


async def _mark_queued(session: AsyncSession, batch: list[tuple[int, int]]) -> None:
    """Give the probes queued now their ``queued_at``, so the sweep does not queue them again meanwhile."""
    if not batch:
        return
    stamp = func.jsonb_build_object("queued_at", utcnow().isoformat())
    await session.execute(
        update(Meeting)
        .where(Meeting.id.in_([meeting_id for meeting_id, _attachment in batch]), Meeting.media_probe_status == PENDING)
        .values(media_probe=Meeting.media_probe.op("||")(stamp))
        .execution_options(synchronize_session=False)
    )


async def _audit(
    session: AsyncSession, scope: ReprobeScope, result: ReprobeResult, actor: User | None, request: Request | None
) -> None:
    from specivo.services.audit_principal import principal_details
    from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

    details: dict[str, Any] = {"scope": scope.name, "count": result.count, "queued": result.queued}
    meeting = scope.meeting
    if meeting is not None:
        details |= {"meeting_id": meeting.id, "number": meeting.number}
    details |= principal_details(actor) if actor is not None else {"cli": True}
    await SecurityAuditService().log_event(
        session,
        AuditEvent.MEETING_MEDIA_REPROBE_REQUESTED,
        user_id=actor.id if actor is not None else None,
        resource_type="meeting" if meeting is not None else None,
        resource_id=meeting.id if meeting is not None else None,
        project_id=meeting.project_id if meeting is not None else None,
        details=details,
        request=request,
    )


async def request_reprobe(
    session: AsyncSession, scope: ReprobeScope, actor: User | None, request: Request | None = None
) -> ReprobeResult:
    """Reset the recordings of *scope* to ``pending`` and queue up to a batch of probes after the commit.

    *actor* is the administrator who asked (None from the command line);
    the caller checked they may. Audited once, also when nothing was in
    scope. The caller commits; the probes are queued only then.
    """
    where = bulk_scope() if scope.meeting is None else and_(Meeting.id == scope.meeting.id, _final())
    reset = await _reset(session, where)
    batch = reset[:SWEEP_BATCH]
    await _mark_queued(session, batch)
    queue_on_commit(session, batch)
    result = ReprobeResult(count=len(reset), queued=len(batch))
    await _audit(session, scope, result, actor, request)
    return result
