"""The technical metadata of a meeting's recording: queue its probe, store the result, clear it.

After an upload or a replace (``meeting_media_service.media_stored``) the
meeting's ``media_probe_status`` is ``pending`` and, once the transaction
commits, ``probe_meeting_media`` is queued. That task (default queue) finds
the stored file and hands its name to ``probe_media_file`` on the isolated
media queue, with ``store_meeting_media_probe`` linked to store what comes
back (:func:`apply_result`). Never in the web request, and nothing here can
fail an upload: a broker that is down only leaves the status ``pending``,
and the hourly sweep (:func:`due_for_probe`) queues the probe again.

A result is stored only while the meeting still holds the recording it was
taken from (a replace or delete in between drops it). Deleting the recording
clears all four columns (:func:`clear`). A recording linked by ``media_url``
is never probed.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.after_commit import AfterCommitQueue
from specivo.models.attachment import Attachment
from specivo.models.meeting import Meeting
from specivo.schemas.media_probe import ProbeResult
from specivo.services import domain_events
from specivo.services.media_probe import playability

logger = logging.getLogger(__name__)

PENDING = "pending"
_PENDING_KEY = "meeting_media_probe:pending"
#: How long a queued probe may wait for a worker; the sweep queues it again after that.
PROBE_EXPIRES_SECONDS = 3000

_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="media-probe")


def clear(meeting: Meeting, status: str | None = None) -> None:
    """Forget the recording's metadata; *status* ``pending`` when a probe is to follow, else None."""
    meeting.media_probe_status = status
    meeting.media_duration_ms = None
    meeting.media_probe = None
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

    queued = 0
    for meeting_id, attachment_id in sorted(set(items)):
        try:
            probe_meeting_media.apply_async(
                args=[meeting_id, attachment_id], expires=PROBE_EXPIRES_SECONDS, retry=False
            )
        except Exception as exc:  # noqa: BLE001 - a dead broker must not fail anything; the sweep retries
            logger.warning("Could not queue the media probe of meeting %d (%s)", meeting_id, type(exc).__name__)
            continue
        queued += 1
    return queued


def _queue_committed(items: list[tuple[int, int]]) -> None:
    """Queue on a worker thread: the broker must not block the event loop."""
    _executor.submit(queue_probes, items)


_pending: AfterCommitQueue[tuple[int, int]] = AfterCommitQueue(_PENDING_KEY, _queue_committed)


def pending_probes(session: AsyncSession) -> list[tuple[int, int]]:
    """The probes the session's transaction will queue when it commits (tests)."""
    return _pending.pending(session)


async def stored_file(session: AsyncSession, meeting_id: int, attachment_id: int) -> str | None:
    """The disk name of the recording *attachment_id* while it is still the meeting's; else None."""
    return await session.scalar(
        select(Attachment.disk_filename)
        .join(Meeting, Meeting.media_attachment_id == Attachment.id)
        .where(Meeting.id == meeting_id, Attachment.id == attachment_id)
    )


def _validated(raw: Any) -> ProbeResult:
    try:
        return ProbeResult.model_validate(raw)
    except ValidationError:
        return ProbeResult(status="failed", error="invalid_result")


async def apply_result(session: AsyncSession, meeting_id: int, attachment_id: int, raw: Any) -> bool:
    """Store the probe result *raw* (validated again) if the meeting still holds *attachment_id*; whether it did.

    Takes the meeting's row lock. Playability is judged again here from the
    stored data, not taken from the worker. The caller commits.
    """
    meeting = await session.scalar(select(Meeting).where(Meeting.id == meeting_id).with_for_update())
    if meeting is None or meeting.media_attachment_id != attachment_id:
        return False
    result = _validated(raw)
    clear(meeting, result.status)
    if result.status == "ok" and result.probe is not None:
        meeting.media_duration_ms = result.duration_ms
        meeting.media_probe = result.probe.model_dump(mode="json")
        meeting.media_playable = playability(result.probe)[0]
    else:
        meeting.media_playable = "unknown"
        meeting.media_probe = {"error": result.error} if result.error else None
    await session.flush()
    await domain_events.meeting_media_changed(session, meeting, None)
    return True


async def due_for_probe(session: AsyncSession, uploaded_before: datetime, limit: int) -> list[tuple[int, int]]:
    """Recordings still ``pending`` that were stored before *uploaded_before*, oldest first, at most *limit*."""
    rows = await session.execute(
        select(Meeting.id, Meeting.media_attachment_id)
        .join(Attachment, Attachment.id == Meeting.media_attachment_id)
        .where(Meeting.media_probe_status == PENDING, Attachment.created_at < uploaded_before)
        .order_by(Attachment.created_at, Meeting.id)
        .limit(limit)
    )
    return [(meeting_id, attachment_id) for meeting_id, attachment_id in rows.all() if attachment_id is not None]
