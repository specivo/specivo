"""The audio-only copy of a meeting's recording: queue its conversion, store the result, retry, give up.

While conversion is on (``meeting_media_settings``), every stored recording
becomes ``pending`` (:func:`schedule`) and, once the transaction commits,
``convert_meeting_media`` is queued (default queue). That task checks that a
media worker with ffmpeg is there, else the recording is ``unavailable`` and
its upload is played as it is; otherwise it claims the conversion
(:func:`claim`: ``converting``, one more attempt, the task id) and hands the
file's name to ``convert_media_file`` on the isolated media queue. The media
worker leaves its result under ``media:result:<task id>`` and the converted
file in ``<MEDIA_OUTPUT_DIR>/<task id>/``; ``collect_meeting_media_conversion``
(default queue) takes both (:func:`finish`): the result is validated against
its schema, the file is copied and checked (``meeting_media_output``), and
only then does it become the meeting's audio copy (``ready``). A failure keeps
the original (admin-only, never played) and purges nothing.

The state is kept in ``media_conversion`` like the probe's: ``{"attempts": n}``
while pending, ``{"attempts", "queued_at", "task"}`` while converting, and
``{"error", "attempts", "at"}`` once failed or unavailable. Every write
checks that the meeting still holds the upload (a replace or delete in
between drops it) and none moves the meeting's ``lock_version``.

The hourly sweep (:func:`due_for_conversion`) queues again what was lost,
what failed for a reason that may pass (:data:`RETRYABLE`) and, while a
converter is ready, what is ``unavailable`` and what was stored while
conversion was off (null status), up to :data:`MAX_ATTEMPTS` attempts. Then
:func:`give_up` marks it ``failed: gave_up``. An administrator may ask for a
new start at any time (:func:`restart`).
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any

from pydantic import ValidationError
from sqlalchemy import DateTime, Integer, and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.after_commit import AfterCommitQueue
from specivo.core.constants import MEETING_MEDIA_SUBDIR
from specivo.models.attachment import Attachment
from specivo.models.meeting import Meeting
from specivo.schemas.media_convert import ConversionResult

logger = logging.getLogger(__name__)

PENDING = "pending"
CONVERTING = "converting"
READY = "ready"
FAILED = "failed"
UNAVAILABLE = "unavailable"
#: Statuses in which the upload is not played (unless conversion is off): the copy is still to come.
PROCESSING = (PENDING, CONVERTING, FAILED)

_PENDING_KEY = "meeting_media_convert:pending"
#: How long a queued conversion may wait for the media worker before the message is dropped.
CONVERT_EXPIRES_SECONDS = 3000
MAX_ATTEMPTS = 5
RETRY_PENDING_AFTER = timedelta(minutes=10)
RETRY_FAILED_AFTER = timedelta(hours=6)
RETRY_UNAVAILABLE_AFTER = timedelta(hours=1)
#: Failure codes that may pass (a fixed mount, an installed ffmpeg, a lighter load); others are final.
RETRYABLE: tuple[str, ...] = (
    "file_missing",
    "timeout",
    "ffmpeg_not_found",
    "ffmpeg_not_runnable",
    "ffprobe_not_found",
    "not_isolated",
    "convert_error",
    "no_result",
    "output_dir_missing",
    "output_exists",
    "output_missing",
    "probe_timeout",
    "probe_file_missing",
    "probe_ffprobe_not_runnable",
    "no_media_worker",
)

_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="media-convert")


def clear(meeting: Meeting, status: str | None = None) -> None:
    """Forget the conversion state; *status* ``pending`` when a conversion is to follow, else None."""
    meeting.media_conversion_status = status
    meeting.media_conversion = {"attempts": 0} if status == PENDING else None
    meeting.media_converted_at = None
    meeting.media_original_purged_at = None


def schedule(session: AsyncSession, meeting: Meeting, conversion_on: bool) -> None:
    """After a recording was stored: ``pending`` and queued once the transaction commits, if conversion is on."""
    if meeting.media_attachment_id is None or not conversion_on:
        clear(meeting)
        return
    clear(meeting, PENDING)
    _pending.append(session, (meeting.id, meeting.media_attachment_id))


def queue_conversions(items: list[tuple[int, int]]) -> int:
    """Queue ``convert_meeting_media`` for each ``(meeting_id, attachment_id)``; how many went. Never raises."""
    from specivo.tasks.meeting_media_convert import convert_meeting_media

    queued = 0
    for meeting_id, attachment_id in sorted(set(items)):
        try:
            convert_meeting_media.apply_async(
                args=[meeting_id, attachment_id], expires=CONVERT_EXPIRES_SECONDS, retry=False
            )
        except Exception as exc:  # noqa: BLE001 - a dead broker must not fail anything; the sweep retries
            logger.warning("Could not queue the conversion of meeting %d (%s)", meeting_id, type(exc).__name__)
            continue
        queued += 1
    return queued


def _queue_committed(items: list[tuple[int, int]]) -> None:
    """Queue on a worker thread: the broker must not block the event loop."""
    _executor.submit(queue_conversions, items)


_pending: AfterCommitQueue[tuple[int, int]] = AfterCommitQueue(_PENDING_KEY, _queue_committed)


def pending_conversions(session: AsyncSession) -> list[tuple[int, int]]:
    """The conversions the session's transaction will queue when it commits (tests)."""
    return _pending.pending(session)


def _attempts() -> ColumnElement[int]:
    return func.coalesce(Meeting.media_conversion["attempts"].astext.cast(Integer), 0)


def _since(field: str) -> ColumnElement[datetime]:
    moment: ColumnElement[datetime] = Meeting.media_conversion[field].astext.cast(DateTime(timezone=True))
    return moment


def _holds(meeting_id: int, attachment_id: int) -> ColumnElement[bool]:
    return and_(
        Meeting.id == meeting_id,
        Meeting.media_attachment_id == attachment_id,
        Meeting.media_audio_attachment_id.is_(None),
    )


def _failure(status: str, code: str, now: datetime) -> dict[str, Any]:
    return {
        "media_conversion_status": status,
        "media_conversion": func.jsonb_build_object("error", code, "attempts", _attempts(), "at", now.isoformat()),
    }


async def _set(session: AsyncSession, where: ColumnElement[bool], values: dict[str, Any]) -> bool:
    done = await session.execute(
        update(Meeting).where(where).values(**values).execution_options(synchronize_session=False)
    )
    return bool(done.rowcount)  # type: ignore[attr-defined]


async def mark_unavailable(
    session: AsyncSession, meeting_id: int, attachment_id: int, code: str, now: datetime
) -> bool:
    """No converter (``code`` says why): the upload is played as it is until one comes. The caller commits."""
    where = and_(_holds(meeting_id, attachment_id), Meeting.media_conversion_status.in_((PENDING, CONVERTING)))
    return await _set(session, where, _failure(UNAVAILABLE, code, now))


async def claim(session: AsyncSession, meeting_id: int, attachment_id: int, task_id: str, now: datetime) -> str | None:
    """Mark the conversion ``converting`` for *task_id* (one more attempt); the file's name in the recordings directory.

    None when the meeting no longer holds *attachment_id* without a copy, or
    its status is not one a conversion starts from, or its file is not in the
    recordings directory (the only one the media worker sees; then it is
    ``failed: outside_media_dir``). The caller commits.
    """
    disk_filename = await session.scalar(
        select(Attachment.disk_filename)
        .join(Meeting, Meeting.media_attachment_id == Attachment.id)
        .where(_holds(meeting_id, attachment_id))
    )
    if disk_filename is None:
        return None
    startable = and_(
        _holds(meeting_id, attachment_id),
        Meeting.media_conversion_status.in_((PENDING, CONVERTING, FAILED, UNAVAILABLE)),
    )
    prefix = f"{MEETING_MEDIA_SUBDIR}/"
    if not disk_filename.startswith(prefix):
        await _set(session, startable, _failure(FAILED, "outside_media_dir", now))
        return None
    claimed = await _set(
        session,
        startable,
        {
            "media_conversion_status": CONVERTING,
            "media_conversion": func.jsonb_build_object(
                "attempts", _attempts() + 1, "queued_at", now.isoformat(), "task", task_id
            ),
        },
    )
    return disk_filename.removeprefix(prefix) if claimed else None


def validated(raw: Any) -> ConversionResult:
    """The media worker's result as the schema reads it; ``failed: invalid_result`` for anything else."""
    try:
        return ConversionResult.model_validate(raw)
    except ValidationError:
        return ConversionResult(status="failed", error="invalid_result")


async def locked_claim(session: AsyncSession, meeting_id: int, attachment_id: int, task_id: str) -> Meeting | None:
    """The meeting, locked, if it is converting *attachment_id* for *task_id*; else None (a stale result)."""
    return await session.scalar(
        select(Meeting)
        .where(
            _holds(meeting_id, attachment_id),
            Meeting.media_conversion_status == CONVERTING,
            Meeting.media_conversion["task"].astext == task_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def record_failure(meeting: Meeting, status: str, code: str, now: datetime) -> None:
    """Store a failed or unavailable conversion on the locked *meeting*, keeping its attempts."""
    attempts = int((meeting.media_conversion or {}).get("attempts", 0))
    meeting.media_conversion_status = status
    meeting.media_conversion = {"error": code, "attempts": attempts, "at": now.isoformat()}


def record_ready(meeting: Meeting, audio: Attachment, now: datetime) -> None:
    """The copy *audio* is stored: it is played from now on, and the original's purge delay starts."""
    meeting.media_audio_attachment_id = audio.id
    meeting.media_conversion_status = READY
    meeting.media_conversion = {"attempts": int((meeting.media_conversion or {}).get("attempts", 0))}
    meeting.media_converted_at = now


def restart(session: AsyncSession, meeting: Meeting) -> None:
    """Start the conversion again from nothing (an administrator's retry), queued once the transaction commits."""
    clear(meeting, PENDING)
    _pending.append(session, (meeting.id, meeting.media_attachment_id))  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------


def lost_converting_after(ceiling_seconds: int) -> timedelta:
    """A conversion claimed this long ago without a result is lost: the queue wait, the run, and a margin."""
    return timedelta(seconds=CONVERT_EXPIRES_SECONDS + ceiling_seconds) + RETRY_PENDING_AFTER


def _code() -> ColumnElement[str]:
    return func.split_part(Meeting.media_conversion["error"].astext, ":", 1)


def _due(now: datetime, ceiling_seconds: int, converter_ready: bool) -> ColumnElement[bool]:
    cutoff = now - RETRY_PENDING_AFTER
    queued = Meeting.media_conversion["queued_at"].astext
    status = Meeting.media_conversion_status
    clauses: list[ColumnElement[bool]] = [
        and_(status == PENDING, Attachment.created_at < cutoff, or_(queued.is_(None), _since("queued_at") < cutoff)),
        and_(status == CONVERTING, _since("queued_at") < now - lost_converting_after(ceiling_seconds)),
        and_(status == FAILED, _code().in_(RETRYABLE), _since("at") < now - RETRY_FAILED_AFTER),
    ]
    if converter_ready:
        clauses += [
            # Stored while conversion was off, or before it existed.
            and_(status.is_(None), Meeting.media_original_purged_at.is_(None)),
            and_(status == UNAVAILABLE, _since("at") < now - RETRY_UNAVAILABLE_AFTER),
        ]
    return or_(*clauses)


async def due_for_conversion(
    session: AsyncSession, now: datetime, limit: int, *, ceiling_seconds: int, converter_ready: bool
) -> list[tuple[int, int]]:
    """Recordings to convert (again), oldest first, at most *limit* (see the module docstring)."""
    rows = await session.execute(
        select(Meeting.id, Meeting.media_attachment_id)
        .join(Attachment, Attachment.id == Meeting.media_attachment_id)
        .where(
            Meeting.media_audio_attachment_id.is_(None),
            _attempts() < MAX_ATTEMPTS,
            _due(now, ceiling_seconds, converter_ready),
        )
        .order_by(Attachment.created_at, Meeting.id)
        .limit(limit)
    )
    return [(meeting_id, attachment_id) for meeting_id, attachment_id in rows.all() if attachment_id is not None]


async def mark_pending(session: AsyncSession, items: list[tuple[int, int]]) -> None:
    """Mark *items* ``pending`` before they are queued again (null and unavailable ones included)."""
    for meeting_id, attachment_id in items:
        await _set(
            session,
            and_(_holds(meeting_id, attachment_id), Meeting.media_conversion_status.is_distinct_from(CONVERTING)),
            {
                "media_conversion_status": PENDING,
                "media_conversion": func.jsonb_build_object("attempts", _attempts()),
            },
        )


async def give_up(session: AsyncSession, now: datetime, ceiling_seconds: int) -> int:
    """Mark ``failed: gave_up`` the conversions still unfinished after :data:`MAX_ATTEMPTS` attempts; how many."""
    stale = or_(
        and_(Meeting.media_conversion_status == PENDING, _since("queued_at") < now - RETRY_PENDING_AFTER),
        and_(
            Meeting.media_conversion_status == CONVERTING,
            _since("queued_at") < now - lost_converting_after(ceiling_seconds),
        ),
    )
    done = await session.execute(
        update(Meeting)
        .where(Meeting.media_audio_attachment_id.is_(None), _attempts() >= MAX_ATTEMPTS, stale)
        .values(**_failure(FAILED, "gave_up", now))
        .execution_options(synchronize_session=False)
    )
    return int(done.rowcount or 0)  # type: ignore[attr-defined]
