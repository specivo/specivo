"""The technical metadata of a meeting's recording: queue its probe, store the result, clear it, retry.

After an upload or a replace (``meeting_media_service.media_stored``) the
meeting's ``media_probe_status`` is ``pending`` and, once the transaction
commits, ``probe_meeting_media`` is queued. That task (default queue) checks
that a media worker is there (:func:`~specivo.services.media_tools_status.media_worker_ready`),
claims the probe (:func:`claim`: one more attempt, and when) and hands the
file's name to ``probe_media_file`` on the isolated media queue. The media
worker cannot queue anything for a main worker: it leaves its result under
``media:result:<task id>``, and ``collect_meeting_media_probe`` (default
queue) picks it up and stores it (:func:`apply_result`), validated again.
Never in the web request, and nothing here can fail an upload.

The probe state is kept in ``media_probe`` while there is no data: while
``pending``, ``{"attempts": n, "queued_at": ...}``; when ``failed`` or
``unavailable``, ``{"error": code, "attempts": n, "at": ...}``. The hourly
sweep (:func:`due_for_probe`) queues again what is pending and was never
queued or lost (a broker or media worker that was down), and what failed for
a reason that may pass (:data:`RETRYABLE`) after :data:`RETRY_FAILED_AFTER`,
up to :data:`MAX_ATTEMPTS` attempts in all; then it gives up (:func:`give_up`,
``failed: gave_up``).

Every write here is a single ``UPDATE`` that checks the meeting still holds
the recording (a replace or delete in between drops it), and none moves the
meeting's ``lock_version``: storing metadata seconds after an upload must not
make a client's next edit a conflict. Deleting the recording clears all four
columns (:func:`clear`). A recording linked by ``media_url`` is never probed.

**Unreadable uploads are deleted.** When ffprobe ran and said the file is
not a recording it can read (:data:`REJECTED`: ``unreadable`` on its own
invalid-data verdict, ``no_media_streams``, ``no_audio_stream``, the last
for a video without sound: meetings are kept for what was said), the same
``UPDATE`` detaches the file and sets ``media_deleted_at`` (no user), the
probe state keeps ``{"error": code, "rejected": true}`` for the meeting's
``media_rejected``, the attachment row goes and its file once the
transaction commits. Audited ``meeting_media_rejected`` with ids, the code
and the main side's own check of the file's first bytes (``main_side``:
``agree`` when they do not look like an accepted media type either,
``disagree`` when they do, ``missing``); the check is recorded, it does not
overrule the verdict. Nothing else deletes: no ffprobe or no worker
(``unavailable``), a timeout, a kill or crash, an unreadable file
(permissions) or any other failure keep the file, and those that may pass
are retried. While a legal hold keeps the meeting, a rejected recording
stays too, only to be downloaded (:func:`_kept_by_hold`).

The verdict comes from the media worker, which is not trusted: a worker
taken over through a decoder bug could get the recordings it is given
deleted by calling them unreadable (owner decision: accepted). More than
:data:`REJECTION_ALARM_COUNT` rejections in :data:`REJECTION_ALARM_WINDOW`
across the instance log a warning and show on the admin dashboard
(:func:`recent_rejections`), which makes that visible.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from sqlalchemy import Select, and_, func, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.after_commit import AfterCommitQueue
from specivo.core.constants import MEDIA_PROBE_KEPT_DOWNLOAD_ONLY, MEETING_MEDIA_SUBDIR
from specivo.models.attachment import MEETING_CONTAINER, Attachment
from specivo.models.meeting import Meeting
from specivo.schemas.media_probe import ProbeResult
from specivo.services import domain_events
from specivo.services.media_probe import playability
from specivo.services.meeting_media_access import DOWNLOAD_ONLY_ERRORS
from specivo.services.meeting_media_jobs import attempts, queue_each, since

logger = logging.getLogger(__name__)

PENDING = "pending"
_PENDING_KEY = "meeting_media_probe:pending"
#: How long a queued probe may wait for the media worker before the message is dropped.
PROBE_EXPIRES_SECONDS = 3000
#: Attempts in all before a recording's probe is given up.
MAX_ATTEMPTS = 5
#: Probes the hourly sweep queues at most per run; an administrator's "probe again" queues as many at once.
SWEEP_BATCH = 100
#: A probe queued this long ago without a result is queued again.
RETRY_PENDING_AFTER = timedelta(minutes=10)
#: A probe that failed for a reason that may pass is tried again after this long.
RETRY_FAILED_AFTER = timedelta(hours=6)
#: Failure codes that may pass (a fixed mount, an installed ffprobe, a lighter load); others are final.
RETRYABLE: tuple[str, ...] = (
    "file_missing",
    "timeout",
    "ffprobe_killed",
    "ffprobe_failed",
    "file_not_readable",
    "ffprobe_not_found",
    "ffprobe_not_runnable",
    "not_isolated",
    "sandbox_unavailable",
    "probe_error",
    "no_result",
)

#: Failure codes that discard the upload: ffprobe read it to the end and found no recording in it.
REJECTED: tuple[str, ...] = ("unreadable", "no_media_streams", "no_audio_stream")

_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="media-probe")


def clear(meeting: Meeting, status: str | None = None) -> None:
    """Forget the recording's metadata; *status* ``pending`` when a probe is to follow, else None."""
    meeting.media_probe_status = status
    meeting.media_duration_ms = None
    meeting.media_probe = {"attempts": 0} if status == PENDING else None
    meeting.media_playable = None


def schedule(session: AsyncSession, meeting: Meeting) -> None:
    """Mark the meeting's recording ``pending`` and queue its probe once the transaction commits."""
    if meeting.media_attachment_id is None:
        clear(meeting)
        return
    clear(meeting, PENDING)
    _pending.append(session, (meeting.id, meeting.media_attachment_id))


def queue_probes(items: list[tuple[int, int]]) -> int:
    """Queue ``probe_meeting_media`` for each ``(meeting_id, attachment_id)``; how many went. Never raises."""
    from specivo.tasks.meetings import probe_meeting_media

    return queue_each(probe_meeting_media, items, PROBE_EXPIRES_SECONDS, "media probe")


def _queue_committed(items: list[tuple[int, int]]) -> None:
    """Queue on a worker thread: the broker must not block the event loop."""
    _executor.submit(queue_probes, items)


_pending: AfterCommitQueue[tuple[int, int]] = AfterCommitQueue(_PENDING_KEY, _queue_committed)


def queue_on_commit(session: AsyncSession, items: Iterable[tuple[int, int]]) -> None:
    """Queue the probe of each ``(meeting_id, attachment_id)`` once the session's transaction commits."""
    for item in items:
        _pending.append(session, item)


def pending_probes(session: AsyncSession) -> list[tuple[int, int]]:
    """The probes the session's transaction will queue when it commits (tests)."""
    return _pending.pending(session)


def _attempts() -> ColumnElement[int]:
    return attempts(Meeting.media_probe)


def _since(field: str) -> ColumnElement[datetime]:
    return since(Meeting.media_probe, field)


def _state(*pairs: Any) -> ColumnElement[Any]:
    """A new probe state from *pairs* (``jsonb_build_object``), keeping the current one's download-only mark.

    The mark (``MEDIA_PROBE_KEPT_DOWNLOAD_ONLY``) is set when a recording whose
    probe crashed ffprobe is probed again (``meeting_media_reprobe``); it
    survives every state but a stored result.
    """
    kept = Meeting.media_probe[MEDIA_PROBE_KEPT_DOWNLOAD_ONLY]
    return func.jsonb_strip_nulls(func.jsonb_build_object(*pairs, MEDIA_PROBE_KEPT_DOWNLOAD_ONLY, kept))


def kept_download_only() -> ColumnElement[bool]:
    """Whether the probe state carries the download-only mark (``MEDIA_PROBE_KEPT_DOWNLOAD_ONLY: true``), as SQL."""
    return func.coalesce(Meeting.media_probe.contains({MEDIA_PROBE_KEPT_DOWNLOAD_ONLY: True}), False)


@dataclass(frozen=True)
class CrashedCopy:
    """A recording on the instance with the same bytes as a new upload, served download only (:func:`crashed_copy`)."""

    meeting_id: int
    attachment_id: int


def _crashed_or_kept() -> ColumnElement[bool]:
    """A recording whose probe crashed ffprobe, or one kept download only while it is probed again, as SQL.

    The same rule as ``meeting_media_access.download_only``.
    """
    code = func.split_part(Meeting.media_probe["error"].astext, ":", 1)
    return or_(
        and_(Meeting.media_probe_status == "failed", code.in_(tuple(DOWNLOAD_ONLY_ERRORS))),
        and_(Meeting.media_probe_status.in_((PENDING, "failed", "unavailable")), kept_download_only()),
    )


def crashed_copy_statement(content_hash: str) -> Select[int, int]:
    """The lookup of :func:`crashed_copy`: ``(meeting_id, attachment_id)``, the oldest match first."""
    return (
        select(Meeting.id, Attachment.id)
        .join(Meeting, Meeting.media_attachment_id == Attachment.id)
        .where(
            Attachment.container_type == literal(MEETING_CONTAINER, literal_execute=True),
            Attachment.content_hash == content_hash,
            _crashed_or_kept(),
        )
        .order_by(Attachment.id)
        .limit(1)
    )


async def crashed_copy(session: AsyncSession, content_hash: str) -> CrashedCopy | None:
    """A recording anywhere on the instance with *content_hash* that is served download only; else None.

    A file that crashed ffprobe once stays suspect when the same bytes come
    back, in any meeting of any project: the new copy is kept download only
    from the start (:func:`keep_download_only`), not played inline while its
    own probe is pending. One indexed lookup
    (``ix_attachments_meeting_content_hash``; the container type is inlined
    so the partial index applies to a prepared statement too).
    """
    if not content_hash:
        return None
    row = (await session.execute(crashed_copy_statement(content_hash))).first()
    return None if row is None else CrashedCopy(int(row[0]), int(row[1]))


def keep_download_only(meeting: Meeting) -> None:
    """Set the download-only mark on the meeting's pending probe state; it is lifted only by a probe that succeeds.

    Only on a recording just stored (:func:`schedule` made it ``pending``).
    """
    if meeting.media_attachment_id is None or meeting.media_probe_status != PENDING:
        raise ValueError("the download-only mark goes on a stored recording whose probe is pending")
    meeting.media_probe = {**(meeting.media_probe or {}), MEDIA_PROBE_KEPT_DOWNLOAD_ONLY: True}


def _holds(meeting_id: int, attachment_id: int) -> ColumnElement[bool]:
    return and_(Meeting.id == meeting_id, Meeting.media_attachment_id == attachment_id)


async def claim(session: AsyncSession, meeting_id: int, attachment_id: int, now: datetime) -> str | None:
    """Count one more attempt for the recording and return its name in the recordings directory; else None.

    None when the meeting no longer holds *attachment_id*, or its file is not
    in the recordings directory (the only one the media worker sees). The
    recording becomes ``pending`` again if it had failed. The caller commits.
    """
    disk_filename = await session.scalar(
        select(Attachment.disk_filename)
        .join(Meeting, Meeting.media_attachment_id == Attachment.id)
        .where(_holds(meeting_id, attachment_id))
    )
    prefix = f"{MEETING_MEDIA_SUBDIR}/"
    if disk_filename is None:
        return None
    if not disk_filename.startswith(prefix):
        # Stored before recordings had their own directory: the media worker cannot see it. Final.
        await session.execute(
            update(Meeting)
            .where(_holds(meeting_id, attachment_id), Meeting.media_probe_status.is_not(None))
            .values(
                media_probe_status="failed",
                media_playable="unknown",
                media_probe=_state("error", "outside_media_dir", "attempts", 0, "at", now.isoformat()),
            )
            .execution_options(synchronize_session=False)
        )
        return None
    claimed = await session.execute(
        update(Meeting)
        .where(_holds(meeting_id, attachment_id), _claimable())
        .values(
            media_probe_status=PENDING,
            media_duration_ms=None,
            media_playable=None,
            media_probe=_state("attempts", _attempts() + 1, "queued_at", now.isoformat()),
        )
        .execution_options(synchronize_session=False)
    )
    if not claimed.rowcount:  # type: ignore[attr-defined]
        return None
    return disk_filename.removeprefix(prefix)


def _claimable() -> ColumnElement[bool]:
    """A probe may start from ``pending``, or from a failure that may pass; never over a stored result.

    So a late message (a backed-up queue after the sweep queued again) never
    probes an ``ok`` recording again, nor one already given up or rejected.
    """
    code = func.split_part(Meeting.media_probe["error"].astext, ":", 1)
    return or_(
        Meeting.media_probe_status == PENDING,
        and_(Meeting.media_probe_status.in_(("failed", "unavailable")), code.in_(RETRYABLE)),
    )


def _validated(raw: Any) -> ProbeResult:
    try:
        return ProbeResult.model_validate(raw)
    except ValidationError:
        return ProbeResult(status="failed", error="invalid_result")


def _stored_values(result: ProbeResult, attempts: int, now: datetime, kept: bool) -> dict[str, Any]:
    if result.status == "ok" and result.probe is not None:
        return {
            "media_probe_status": "ok",
            "media_duration_ms": result.duration_ms,
            "media_probe": result.probe.model_dump(mode="json"),
            "media_playable": playability(result.probe)[0],
        }
    state: dict[str, Any] = {"error": result.error or "unknown", "attempts": attempts, "at": now.isoformat()}
    if kept:
        state[MEDIA_PROBE_KEPT_DOWNLOAD_ONLY] = True
    return {
        "media_probe_status": result.status,
        "media_duration_ms": None,
        "media_probe": state,
        "media_playable": "unknown",
    }


def rejected(result: ProbeResult) -> bool:
    """Whether *result* is a verdict that discards the upload (:data:`REJECTED`)."""
    return result.status == "failed" and result.error in REJECTED


async def apply_result(
    session: AsyncSession, meeting_id: int, attachment_id: int, raw: Any, now: datetime
) -> ProbeResult | None:
    """Store the probe result *raw* (validated again) if the meeting still holds *attachment_id*; what was stored.

    Only a ``pending`` recording takes a result; None when it did not. Playability
    is judged again here from the data, not taken from the worker. A
    :func:`rejected` verdict discards the upload (see the module docstring).
    The caller commits.
    """
    row = (
        await session.execute(
            select(_attempts(), kept_download_only()).where(
                _holds(meeting_id, attachment_id), Meeting.media_probe_status == PENDING
            )
        )
    ).first()
    if row is None:
        return None
    attempts, kept = row
    result = _validated(raw)
    on_hold = rejected(result) and await _kept_by_hold(session, meeting_id)
    discard = rejected(result) and not on_hold
    # A discarded upload leaves no file to keep download only.
    values = _stored_values(result, int(attempts), now, on_hold or (bool(kept) and not discard))
    if discard:
        values.update(
            media_attachment_id=None,
            media_deleted_at=now,
            media_deleted_by_id=None,
            media_probe={**values["media_probe"], "rejected": True},
        )
    done = await session.execute(
        update(Meeting)
        .where(_holds(meeting_id, attachment_id), Meeting.media_probe_status == PENDING)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if not done.rowcount:  # type: ignore[attr-defined]
        return None
    meeting = await session.scalar(
        select(Meeting).where(Meeting.id == meeting_id).execution_options(populate_existing=True)
    )
    if meeting is not None:
        if discard:
            await _discard(session, meeting, attachment_id, str(result.error), now)
            restore_original(session, meeting)
        elif kept and result.status == "ok":
            await _audit_download_only_lifted(session, meeting, attachment_id)
        if not discard and result.status == "ok":
            from specivo.services.speech import playback_copy

            await playback_copy.drop_replaced_original(session, meeting)
        await domain_events.meeting_media_changed(session, meeting, None)
    return result


async def _kept_by_hold(session: AsyncSession, meeting_id: int) -> bool:
    """Whether a legal hold keeps the recording although it was rejected: it is then only downloaded.

    A rejected playback copy may go, since the original takes its place. The
    meeting's row lock comes first: setting a hold waits for it.
    """
    from specivo.conversations import api as conversations

    row = (
        await session.execute(
            select(Meeting.conversation_id, Meeting.media_original_attachment_id)
            .where(Meeting.id == meeting_id)
            .with_for_update()
        )
    ).first()
    if row is None or row[1] is not None:
        return False
    return bool(await conversations.retention.held_among(session, [row[0]]))


async def _audit_download_only_lifted(session: AsyncSession, meeting: Meeting, attachment_id: int) -> None:
    """Audit ``meeting_media_download_only_lifted``: a recording kept download only probed fine and plays again.

    Kept download only: it crashed ffprobe and was probed again, or it has
    the bytes of one that did (:func:`crashed_copy`).

    The verdict comes from the media worker, which is not trusted; the row
    makes the lifted restriction visible.
    """
    from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

    await SecurityAuditService().log_event(
        session,
        AuditEvent.MEETING_MEDIA_DOWNLOAD_ONLY_LIFTED,
        user_id=None,
        resource_type="meeting",
        resource_id=meeting.id,
        project_id=meeting.project_id,
        details={"number": meeting.number, "attachment_id": attachment_id},
    )
    logger.warning("Meeting media: the recording of meeting %d probed fine and plays inline again", meeting.id)


#: Rejections across the instance within the window past which the media worker looks suspect.
REJECTION_ALARM_COUNT = 10
REJECTION_ALARM_WINDOW = timedelta(hours=1)


def _main_side_check(path: Path, declared: str | None) -> str:
    """Whether the trusted side agrees, from the first bytes, that the file is not media: agree, disagree or missing."""
    from specivo.services.meeting_media_types import sniff

    try:
        with path.open("rb") as handle:
            head = handle.read(4096)
    except OSError:
        return "missing"
    return "disagree" if sniff(head, declared) is not None else "agree"


def restore_original(session: AsyncSession, meeting: Meeting) -> bool:
    """A rejected playback copy gives way to the original kept next to it: the original is the recording again.

    It is probed again (its metadata went with the copy's). False when no
    original was kept.
    """
    original = meeting.media_original_attachment_id
    if original is None or meeting.media_attachment_id is not None:
        return False
    meeting.media_attachment_id = original
    meeting.media_original_attachment_id = None
    meeting.media_deleted_at = None
    meeting.media_deleted_by_id = None
    schedule(session, meeting)
    return True


async def _discard(session: AsyncSession, meeting: Meeting, attachment_id: int, code: str, now: datetime) -> None:
    """Delete the rejected upload's row (its file goes after the commit) and audit ``meeting_media_rejected``."""
    import asyncio

    from specivo.services.attachment_service import AttachmentService
    from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

    attachment = await session.get(Attachment, attachment_id)
    check = "missing"
    if attachment is not None:
        path = AttachmentService.upload_dir() / attachment.disk_filename
        check = await asyncio.to_thread(_main_side_check, path, attachment.content_type)
        await AttachmentService().delete(session, attachment, user=None)
    await SecurityAuditService().log_event(
        session,
        AuditEvent.MEETING_MEDIA_REJECTED,
        user_id=None,
        resource_type="meeting",
        resource_id=meeting.id,
        project_id=meeting.project_id,
        details={"number": meeting.number, "attachment_id": attachment_id, "reason": code, "main_side": check},
    )
    logger.info("Meeting media: deleted the recording of meeting %d (%s, main side: %s)", meeting.id, code, check)
    recent = await recent_rejections(session, now)
    if rejection_alarm(recent):
        logger.warning(
            "Meeting media: %d recordings rejected in the last hour; check the media worker (celery-media)", recent
        )


async def recent_rejections(session: AsyncSession, now: datetime) -> int:
    """How many recordings were rejected across the instance in the last :data:`REJECTION_ALARM_WINDOW`."""
    from specivo.models.security_audit import SecurityAuditLog
    from specivo.services.security_audit_service import AuditEvent

    count = await session.scalar(
        select(func.count())
        .select_from(SecurityAuditLog)
        .where(
            SecurityAuditLog.event_type == AuditEvent.MEETING_MEDIA_REJECTED,
            SecurityAuditLog.created_at >= now - REJECTION_ALARM_WINDOW,
        )
    )
    return int(count or 0)


def rejection_alarm(count: int) -> bool:
    """Whether *count* rejections in the window are unusual (:data:`REJECTION_ALARM_COUNT`)."""
    return count > REJECTION_ALARM_COUNT


def rejection(meeting: Meeting) -> str | None:
    """The code the meeting's last upload was discarded for (:data:`REJECTED`), or None."""
    state = meeting.media_probe
    if meeting.media_attachment_id is not None or meeting.media_probe_status != "failed":
        return None
    if not isinstance(state, dict) or state.get("rejected") is not True:
        return None
    code = state.get("error")
    return code if code in REJECTED else None


def _retryable_failure(now: datetime) -> ColumnElement[bool]:
    code = func.split_part(Meeting.media_probe["error"].astext, ":", 1)
    return and_(
        Meeting.media_probe_status.in_(("failed", "unavailable")),
        code.in_(RETRYABLE),
        _since("at") < now - RETRY_FAILED_AFTER,
    )


def _lost_pending(now: datetime) -> ColumnElement[bool]:
    cutoff = now - RETRY_PENDING_AFTER
    queued = Meeting.media_probe["queued_at"].astext
    return and_(
        Meeting.media_probe_status == PENDING,
        Attachment.created_at < cutoff,
        or_(queued.is_(None), _since("queued_at") < cutoff),
    )


async def due_for_probe(session: AsyncSession, now: datetime, limit: int) -> list[tuple[int, int]]:
    """Recordings to probe again (see the module docstring), oldest first, at most *limit*."""
    rows = await session.execute(
        select(Meeting.id, Meeting.media_attachment_id)
        .join(Attachment, Attachment.id == Meeting.media_attachment_id)
        .where(_attempts() < MAX_ATTEMPTS, or_(_lost_pending(now), _retryable_failure(now)))
        .order_by(Attachment.created_at, Meeting.id)
        .limit(limit)
    )
    return [(meeting_id, attachment_id) for meeting_id, attachment_id in rows.all() if attachment_id is not None]


async def give_up(session: AsyncSession, now: datetime) -> int:
    """Mark ``failed: gave_up`` the recordings still pending after :data:`MAX_ATTEMPTS` attempts; how many."""
    done = await session.execute(
        update(Meeting)
        .where(
            Meeting.media_probe_status == PENDING,
            _attempts() >= MAX_ATTEMPTS,
            _since("queued_at") < now - RETRY_PENDING_AFTER,
        )
        .values(
            media_probe_status="failed",
            media_playable="unknown",
            media_probe=_state("error", "gave_up", "attempts", _attempts(), "at", now.isoformat()),
        )
        .execution_options(synchronize_session=False)
    )
    return int(done.rowcount or 0)  # type: ignore[attr-defined]
