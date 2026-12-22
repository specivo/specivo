"""Bounds on meeting recordings beyond the size of one file: project quota, concurrent uploads, free space.

Three instance settings, each ``0`` to turn it off:

- ``MEETING_MEDIA_PROJECT_QUOTA_GB`` (default 20): the recordings of all
  meetings of one project together, whoever may open them. An upload that
  would pass it is 413 ``media_quota_exceeded`` (the per-file limit stays 413
  ``media_too_large``). A replacement counts the meeting's old recording as
  freed.
- ``MEETING_MEDIA_MAX_CONCURRENT_UPLOADS`` (default 2): media uploads one
  user runs at the same time. One more is 429 ``media_uploads_busy`` with
  ``Retry-After``.
- ``MEETING_MEDIA_MIN_FREE_GB`` (default 2): the free space the attachments
  volume keeps after an upload. 507 ``insufficient_storage`` when the upload
  would leave less: its declared ``Content-Length``, or the largest body an
  upload may have when it sends none; then again while it is written, and
  once it is on disk.

When each is checked (:func:`admit` before the body, :func:`check_stored`
after it):

1. free space, before the concurrent cap: it costs nothing to refuse;
2. the concurrent cap: an upload lease in Valkey, held until the upload's
   transaction ends (:func:`upload_slot`);
3. the quota against the declared size, before the body is read; then while
   it arrives (``meeting_media_upload.receive`` stops at the room left); and
   again once the file is on disk, under the meeting's row lock and the
   project's quota lock, before the file is moved into place: two uploads to
   different meetings of one project cannot both take the last room;
4. free space while the body is written (``meeting_media_upload.receive``
   checks once per batch of about 1 MiB), and again with the file on disk.

Parallel uploads are not added up in a shared total: each write checks the
volume's real free space, which already holds what the others wrote, so
together they can pass the reserve by at most about one batch each.

Every refusal leaves nothing on disk: before the body nothing was written,
and after it the receiver or the caller discards the file.

Upload leases are members of a sorted set per user, scored by when they
expire (Valkey's own clock). A lease lasts :data:`LEASE_SECONDS` and is
renewed while the upload runs, so a crashed process holds its slot for that
long at most. If Valkey cannot be reached the upload is allowed (logged as a
warning): the free-space check still protects the disk. A full connection pool
is load, not an outage: 503, as for the rate limiter.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import Request
from redis.exceptions import MaxConnectionsError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.constants import MEETING_MEDIA_UPLOAD_OVERHEAD_BYTES
from specivo.core.error_text import describe_error
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.core.lock_namespaces import LockNamespace
from specivo.core.redis import REDIS_ERRORS, get_redis, pool_exhausted
from specivo.models.meeting import Meeting
from specivo.models.user import User
from specivo.services.meeting_media_store import project_media_bytes

logger = logging.getLogger(__name__)

CODE_QUOTA_EXCEEDED = "media_quota_exceeded"
CODE_UPLOADS_BUSY = "media_uploads_busy"
CODE_INSUFFICIENT_STORAGE = "insufficient_storage"
GB = 1024**3
#: How long an upload lease lasts without being renewed, and how often a running upload renews it.
LEASE_SECONDS = 120
RENEW_SECONDS = 30
#: What a 429 ``media_uploads_busy`` asks the client to wait, in seconds.
BUSY_RETRY_AFTER_SECONDS = 30
_LEASE_KEY = "meeting-media:uploads:{user_id}"

# Drop expired leases, then take one unless the user holds ARGV[1] (the cap) already: 1 taken, 0 refused.
_ACQUIRE_SCRIPT = """
local now = tonumber(redis.call('TIME')[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then
    return 0
end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[3]), ARGV[2])
redis.call('EXPIRE', KEYS[1], ARGV[3])
return 1
"""
# Push a lease's expiry out while it is still held: 1 renewed, 0 gone (expired and dropped meanwhile).
_RENEW_SCRIPT = """
if not redis.call('ZSCORE', KEYS[1], ARGV[1]) then
    return 0
end
local now = tonumber(redis.call('TIME')[1])
redis.call('ZADD', KEYS[1], 'XX', now + tonumber(ARGV[2]), ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[2])
return 1
"""


def quota_exceeded() -> AppError:
    return AppError(
        code=CODE_QUOTA_EXCEEDED,
        message=_("This project's recordings would take more than %(gb)s GB. Delete a recording first.")
        % {"gb": get_settings().meeting_media_project_quota_gb},
        status_code=413,
    )


def uploads_busy() -> AppError:
    return AppError(
        code=CODE_UPLOADS_BUSY,
        message=_("You are already uploading %(n)s recordings. Try again when one has finished.")
        % {"n": get_settings().meeting_media_max_concurrent_uploads},
        status_code=429,
        headers={"Retry-After": str(BUSY_RETRY_AFTER_SECONDS)},
    )


def insufficient_storage() -> AppError:
    return AppError(
        code=CODE_INSUFFICIENT_STORAGE,
        message=_("The server is short of disk space for recordings. Ask an administrator."),
        status_code=507,
    )


# ---------------------------------------------------------------------------
# Free space
# ---------------------------------------------------------------------------


def _existing(directory: Path) -> Path:
    """*directory*, or its nearest ancestor that exists (the attachments directory is made on first upload)."""
    for candidate in (directory, *directory.parents):
        if candidate.exists():
            return candidate
    return directory


def reserve_bytes() -> int:
    """The free space the attachments volume keeps (``MEETING_MEDIA_MIN_FREE_GB``) in bytes; 0 when unchecked."""
    return get_settings().meeting_media_min_free_gb * GB


def check_free_space(directory: Path, incoming: int) -> None:
    """507 when writing *incoming* more bytes would leave less than ``MEETING_MEDIA_MIN_FREE_GB`` free."""
    reserve = reserve_bytes()
    if reserve == 0:
        return
    free = shutil.disk_usage(_existing(directory)).free
    if free - incoming < reserve:
        logger.warning("Meeting media upload refused: %s bytes free, %s kept in reserve", free, reserve)
        raise insufficient_storage()


# ---------------------------------------------------------------------------
# Project quota
# ---------------------------------------------------------------------------


def quota_bytes() -> int:
    """The project quota in bytes; 0 when there is none."""
    return get_settings().meeting_media_project_quota_gb * GB


async def quota_room(session: AsyncSession, meeting: Meeting) -> int | None:
    """Bytes the meeting's recording may take within its project's quota (its current one counted as freed).

    None when there is no quota. May be 0 or negative: a project already at
    or over its quota (for example after the setting was lowered).
    """
    quota = quota_bytes()
    if quota == 0:
        return None
    used = await project_media_bytes(session, meeting.project_id, excluding_meeting_id=meeting.id)
    return quota - used


def check_room(room: int | None, incoming: int) -> None:
    """413 ``media_quota_exceeded`` when *incoming* bytes do not fit in *room* (None: no quota)."""
    if room is not None and incoming > room:
        raise quota_exceeded()


async def _lock_project_quota(session: AsyncSession, project_id: int) -> None:
    """Serialise the final quota checks of one project's uploads until the transaction ends."""
    await session.execute(select(func.pg_advisory_xact_lock(int(LockNamespace.MEETING_MEDIA_QUOTA), project_id)))


async def check_stored(session: AsyncSession, meeting: Meeting, filesize: int, directory: Path) -> None:
    """The last checks of a received file, under the meeting's row lock, before it is moved into place.

    Free space with the file already on disk, then the quota under the
    project's quota lock (held until the transaction commits, so the next
    upload of the project counts this one).
    """
    await asyncio.to_thread(check_free_space, directory, 0)
    if quota_bytes() == 0:
        return
    await _lock_project_quota(session, meeting.project_id)
    check_room(await quota_room(session, meeting), filesize)


# ---------------------------------------------------------------------------
# Concurrent uploads
# ---------------------------------------------------------------------------


async def _acquire(key: str, lease: str, cap: int) -> bool | None:
    """Take a lease: True taken, False the user is at the cap, None Valkey unreachable (fail open)."""
    try:
        redis = await get_redis()
        taken = await redis.eval(_ACQUIRE_SCRIPT, 1, key, cap, lease, LEASE_SECONDS)
    except MaxConnectionsError:
        raise pool_exhausted() from None
    except REDIS_ERRORS as exc:
        logger.warning("Meeting media upload cap: Valkey unavailable (%s), allowing the upload", describe_error(exc))
        return None
    return bool(taken)


async def _renew_until_cancelled(key: str, lease: str) -> None:
    """Renew the lease every :data:`RENEW_SECONDS` while the upload runs; errors are logged, never raised."""
    while True:
        await asyncio.sleep(RENEW_SECONDS)
        try:
            redis = await get_redis()
            renewed = await redis.eval(_RENEW_SCRIPT, 1, key, lease, LEASE_SECONDS)
        except REDIS_ERRORS as exc:
            logger.warning("Meeting media upload cap: could not renew a lease (%s)", describe_error(exc))
            continue
        if not renewed:
            # Expired or dropped (Valkey restarted): the upload goes on, uncounted; the free-space checks still hold.
            logger.warning("Meeting media upload cap: an upload lost its lease and is no longer counted")


async def _release(key: str, lease: str) -> None:
    try:
        redis = await get_redis()
        await redis.zrem(key, lease)
    except REDIS_ERRORS as exc:
        # It expires on its own after LEASE_SECONDS.
        logger.warning("Meeting media upload cap: could not release a lease (%s)", describe_error(exc))


@asynccontextmanager
async def upload_slot(user_id: int) -> AsyncIterator[None]:
    """Hold one of the user's upload slots (``MEETING_MEDIA_MAX_CONCURRENT_UPLOADS``) for the block; else 429."""
    cap = get_settings().meeting_media_max_concurrent_uploads
    if cap == 0:
        yield
        return
    key = _LEASE_KEY.format(user_id=user_id)
    lease = uuid.uuid4().hex
    taken = await _acquire(key, lease, cap)
    if taken is False:
        raise uploads_busy()
    if taken is None:
        yield
        return
    renewer = asyncio.create_task(_renew_until_cancelled(key, lease))
    try:
        yield
    finally:
        renewer.cancel()
        # Wait for the renewer without swallowing a cancellation of this task, and release even if it is cancelled.
        await asyncio.wait([renewer])
        await asyncio.shield(_release(key, lease))


# ---------------------------------------------------------------------------
# Before the body
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Admission:
    """An upload let in: *room* is the most its file may take within the project's quota (None: no quota)."""

    room: int | None


def body_bound() -> int:
    """The largest body an upload may have: the file limit and its envelope."""
    return get_settings().meeting_media_max_size_mb * 1024 * 1024 + MEETING_MEDIA_UPLOAD_OVERHEAD_BYTES


def declared_size(request: Request) -> int | None:
    """The request's ``Content-Length``; None when it sends none usable."""
    raw = request.headers.get("content-length")
    if raw is None or not (raw.isascii() and raw.isdigit()):
        return None
    return int(raw)


@asynccontextmanager
async def admit(
    session: AsyncSession, meeting: Meeting, user: User, request: Request, directory: Path
) -> AsyncIterator[Admission]:
    """Let an upload in before its body is read, holding the user's upload slot for the block.

    Free space for the declared body (the largest allowed body when none is
    declared), then the concurrent cap, then the quota for the smallest file
    the declared body can carry (the body less its envelope; at least one
    byte, so a project at its quota is refused at once). The caller receives
    the file and stores it inside the block.
    """
    declared = declared_size(request)
    if declared is not None and declared > body_bound():
        # The receiver refuses it as ``media_too_large`` before reading a byte: that answer wins.
        yield Admission(room=None)
        return
    await asyncio.to_thread(check_free_space, directory, body_bound() if declared is None else declared)
    async with upload_slot(user.id):
        room = await quota_room(session, meeting)
        check_room(room, max((declared or 0) - MEETING_MEDIA_UPLOAD_OVERHEAD_BYTES, 1))
        yield Admission(room=room)
