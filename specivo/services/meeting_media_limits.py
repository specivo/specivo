"""Bounds on meeting recordings beyond the size of one file: project quota, concurrent uploads and streams, free space.

Five instance settings, each ``0`` to turn it off:

- ``MEETING_MEDIA_PROJECT_QUOTA_GB`` (default 20): the recordings of all
  meetings of one project together, whoever may open them. An upload that
  would pass it is 413 ``media_quota_exceeded`` (the per-file limit stays 413
  ``media_too_large``). A replacement counts the meeting's old recording as
  freed.
- ``MEETING_MEDIA_MAX_CONCURRENT_UPLOADS`` (default 2): media uploads one
  user runs at the same time. One more is 429 ``media_uploads_busy`` with
  ``Retry-After``. An agent acting for a person counts against that person
  (:func:`lease_subject`), so a person's keys and agents cannot each take two
  and together fill the instance's slots.
- ``MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL`` (default 20): media uploads
  the whole instance runs at the same time, taken after the user's own slot,
  so only an authenticated caller allowed to upload can hold one. One more is
  the same 429 ``media_uploads_busy`` with ``Retry-After``. The bundled
  nginx's instance-wide upload cap (200) is only a backstop above it: it
  counts connections before authentication, so anyone could fill it.
- ``MEETING_MEDIA_MAX_STREAMS_PER_USER`` (default 10): stream and download
  responses of recordings one user has open at the same time
  (:func:`take_stream_slot`: taken once the reader may have the file, before
  its audit row, and held by the response until its body ends; a ``HEAD``
  takes none). One more is
  429 ``media_streams_busy`` with ``Retry-After: 5``, never audited (a
  client that retries would fill the log). An agent acting for a person counts against that person
  (:func:`lease_subject`), so one person's browser and agents share the
  allowance and cannot fill the bundled nginx's instance-wide cap alone.
- ``MEETING_MEDIA_MIN_FREE_GB`` (default 2): the free space the attachments
  volume keeps after an upload. 507 ``insufficient_storage`` when the upload
  would leave less: its declared ``Content-Length``, or the largest body an
  upload may have when it sends none; then again while it is written, and
  once it is on disk.

When each is checked (:func:`admit` before the body, :func:`check_stored`
after it):

1. free space, before the concurrent cap: it costs nothing to refuse;
2. the concurrent caps: an upload lease of the user, then one of the
   instance, in Valkey, both held until the upload's transaction ends
   (:func:`upload_slot`);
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

Upload and stream leases (:class:`LeasePool`, one sorted set per pool and
user; the instance's uploads are one sorted set) are scored by when they
expire (Valkey's own clock). A lease lasts :data:`LEASE_SECONDS` and is
renewed while the upload or the response runs, so a crashed process holds
its slot for that long at most. A request cancelled while its lease is being
taken gives it back as soon as Valkey has answered (:func:`take`). If Valkey cannot
be reached the upload or the stream is allowed (logged as a warning): for
uploads the free-space check still protects the disk, for streams the nginx
caps still hold. A full connection pool is load, not an outage: 503, as for
the rate limiter.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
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
from specivo.services import acting_principal
from specivo.services.meeting_media_store import project_media_bytes

logger = logging.getLogger(__name__)

CODE_QUOTA_EXCEEDED = "media_quota_exceeded"
CODE_UPLOADS_BUSY = "media_uploads_busy"
CODE_STREAMS_BUSY = "media_streams_busy"
CODE_INSUFFICIENT_STORAGE = "insufficient_storage"
GB = 1024**3
#: How long an upload lease lasts without being renewed, and how often a running upload renews it.
LEASE_SECONDS = 120
RENEW_SECONDS = 30
#: How long a stream lease lasts between being taken and the response holding it (which renews it at once):
#: a response that never runs (its request failed after the slot was taken) gives its slot back this soon.
UNHELD_SECONDS = 30
#: What a 429 ``media_uploads_busy`` asks the client to wait, in seconds.
BUSY_RETRY_AFTER_SECONDS = 30
#: What a 429 ``media_streams_busy`` asks the client to wait, in seconds.
STREAMS_BUSY_RETRY_AFTER_SECONDS = 5

# Drop expired leases, then take one unless the set holds ARGV[1] (the cap) already: 1 taken, 0 refused.
# The lease lasts ARGV[3] seconds; the set itself ARGV[4] (never shorter than any lease in it).
_ACQUIRE_SCRIPT = """
local now = tonumber(redis.call('TIME')[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then
    return 0
end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[3]), ARGV[2])
redis.call('EXPIRE', KEYS[1], ARGV[4])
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


def instance_uploads_busy() -> AppError:
    return AppError(
        code=CODE_UPLOADS_BUSY,
        message=_("Too many recordings are being uploaded to this server right now. Try again in a minute."),
        status_code=429,
        headers={"Retry-After": str(BUSY_RETRY_AFTER_SECONDS)},
    )


def streams_busy() -> AppError:
    return AppError(
        code=CODE_STREAMS_BUSY,
        message=_("You have %(n)s recordings playing or downloading already. Try again when one has finished.")
        % {"n": get_settings().meeting_media_max_streams_per_user},
        status_code=429,
        headers={"Retry-After": str(STREAMS_BUSY_RETRY_AFTER_SECONDS)},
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
# Concurrent uploads and streams: lease pools per user, and the instance's uploads
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LeasePool:
    """One kind of lease: its Valkey key, its cap (a setting, 0 = none) and its refusal."""

    #: Names the pool in log lines ("upload", "stream", "instance upload").
    name: str
    #: The sorted set of one user's leases; ``{user_id}`` is filled in. A key without it is one set for everyone.
    key: str
    cap: Callable[[], int]
    busy: Callable[[], AppError]


UPLOADS = LeasePool(
    name="upload",
    key="meeting-media:uploads:{user_id}",
    cap=lambda: get_settings().meeting_media_max_concurrent_uploads,
    busy=uploads_busy,
)
#: All uploads of the instance: one sorted set, whatever the user (its key has no ``{user_id}``).
INSTANCE_UPLOADS = LeasePool(
    name="instance upload",
    key="meeting-media:uploads-instance",
    cap=lambda: get_settings().meeting_media_max_concurrent_uploads_total,
    busy=instance_uploads_busy,
)
#: The user id an instance-wide pool is taken for; its key ignores it.
INSTANCE = 0
STREAMS = LeasePool(
    name="stream",
    key="meeting-media:streams:{user_id}",
    cap=lambda: get_settings().meeting_media_max_streams_per_user,
    busy=streams_busy,
)


async def _acquire(pool: LeasePool, key: str, lease: str, cap: int, ttl: int) -> bool | None:
    """Take a lease for *ttl* seconds: True taken, False the user is at the cap, None Valkey unreachable (fail open)."""
    try:
        redis = await get_redis()
        taken = await redis.eval(_ACQUIRE_SCRIPT, 1, key, cap, lease, ttl, LEASE_SECONDS)
    except MaxConnectionsError:
        raise pool_exhausted() from None
    except REDIS_ERRORS as exc:
        logger.warning(
            "Meeting media %s cap: Valkey unavailable (%s), allowing the %s", pool.name, describe_error(exc), pool.name
        )
        return None
    return bool(taken)


async def _renew(pool: LeasePool, key: str, lease: str) -> bool:
    """Push the lease out to :data:`LEASE_SECONDS`; False once it is gone for good (stop renewing it)."""
    try:
        redis = await get_redis()
        renewed = await redis.eval(_RENEW_SCRIPT, 1, key, lease, LEASE_SECONDS)
    except REDIS_ERRORS as exc:
        logger.warning("Meeting media %s cap: could not renew a lease (%s)", pool.name, describe_error(exc))
        return True
    if not renewed:
        # Expired or dropped (Valkey restarted): the work goes on, uncounted; the other bounds still hold.
        # Said once: renewing would only find it gone again.
        logger.warning("Meeting media %s cap: a %s lost its lease and is no longer counted", pool.name, pool.name)
        return False
    return True


async def _renew_until_cancelled(pool: LeasePool, key: str, lease: str) -> None:
    """Renew the lease every :data:`RENEW_SECONDS` while it is held; never raises."""
    while True:
        await asyncio.sleep(RENEW_SECONDS)
        if not await _renew(pool, key, lease):
            return


async def _release(pool: LeasePool, key: str, lease: str) -> None:
    try:
        redis = await get_redis()
        await redis.zrem(key, lease)
    except REDIS_ERRORS as exc:
        # It expires on its own after LEASE_SECONDS.
        logger.warning("Meeting media %s cap: could not release a lease (%s)", pool.name, describe_error(exc))


@dataclass(frozen=True)
class Lease:
    """A lease taken from a pool (:func:`take`); *key* is None when it is not counted (no cap, or no Valkey).

    Taking and holding are apart so a lease can be taken before work that may
    still fail (and must then :meth:`release` it) and held by what runs later
    (a response, while it sends its body). One taken and never held nor
    released lapses after its *ttl*: nothing renews it. Holding renews it to
    :data:`LEASE_SECONDS` at once when its *ttl* is shorter.
    """

    pool: LeasePool
    key: str | None = None
    lease: str = ""
    ttl: int = LEASE_SECONDS

    async def release(self) -> None:
        """Give the lease back now, even if the caller is being cancelled."""
        if self.key is not None:
            await asyncio.shield(_release(self.pool, self.key, self.lease))

    @asynccontextmanager
    async def held(self) -> AsyncIterator[None]:
        """Keep the lease for the block, renewed while it runs, and release it when the block ends, however."""
        if self.key is None:
            yield
            return
        if self.ttl < LEASE_SECONDS and not await _renew(self.pool, self.key, self.lease):
            # Lapsed before it was held: the block runs uncounted, as when Valkey is unreachable.
            yield
            return
        renewer = asyncio.create_task(_renew_until_cancelled(self.pool, self.key, self.lease))
        try:
            yield
        finally:
            renewer.cancel()
            try:
                # Wait for the renewer without swallowing a cancellation of this task...
                await asyncio.wait([renewer])
            finally:
                # ...and release even if this task is cancelled meanwhile (a released lease is never renewed back).
                await self.release()


#: Give-backs of leases whose taker was cancelled, kept referenced until they finish.
_give_backs: set[asyncio.Task[None]] = set()


async def _give_back_once_taken(acquiring: asyncio.Future[bool | None], pool: LeasePool, key: str, lease: str) -> None:
    """Release *lease* if the acquire its cancelled taker left running takes it."""
    try:
        taken = await acquiring
    except Exception:  # noqa: BLE001 - nothing was taken (pool exhausted): nothing to give back
        return
    if taken:
        await _release(pool, key, lease)


async def take(pool: LeasePool, user_id: int, *, ttl: int = LEASE_SECONDS) -> Lease:
    """Take one of *user_id*'s leases of *pool* for *ttl* seconds; the pool's refusal when they hold its cap.

    A caller cancelled while Valkey is asked does not leave the lease behind
    for :data:`LEASE_SECONDS`: the ask runs on and a lease it takes is
    released at once (for the instance-wide pool one leaked lease would hold
    a slot of everyone's).
    """
    cap = pool.cap()
    if cap == 0:
        return Lease(pool)
    key = pool.key.format(user_id=user_id)
    lease = uuid.uuid4().hex
    acquiring = asyncio.ensure_future(_acquire(pool, key, lease, cap, ttl))
    try:
        taken = await asyncio.shield(acquiring)
    except asyncio.CancelledError:
        give_back = asyncio.create_task(_give_back_once_taken(acquiring, pool, key, lease))
        _give_backs.add(give_back)
        give_back.add_done_callback(_give_backs.discard)
        raise
    if taken is False:
        raise pool.busy()
    if taken is None:
        return Lease(pool)
    return Lease(pool, key, lease, ttl)


@asynccontextmanager
async def lease_slot(pool: LeasePool, user_id: int) -> AsyncIterator[None]:
    """Hold one of *user_id*'s leases of *pool* for the block, renewed while it runs; else the pool's refusal."""
    lease = await take(pool, user_id)
    async with lease.held():
        yield


@asynccontextmanager
async def upload_slot(user_id: int) -> AsyncIterator[None]:
    """Hold one of the user's upload slots and one of the instance's for the block; else 429 ``media_uploads_busy``.

    The user's first (``MEETING_MEDIA_MAX_CONCURRENT_UPLOADS``), so a user at
    their own cap never takes an instance slot; then the instance's
    (``MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL``). Both are released when
    the block ends, however it ends.
    """
    async with lease_slot(UPLOADS, user_id), lease_slot(INSTANCE_UPLOADS, INSTANCE):
        yield


def stream_slot(user_id: int) -> AbstractAsyncContextManager[None]:
    """Hold one of the user's stream slots (``MEETING_MEDIA_MAX_STREAMS_PER_USER``) for the block; else 429.

    For a holder that is one block; a recording response takes its slot with :func:`take_stream_slot`.
    """
    return lease_slot(STREAMS, user_id)


def lease_subject(user: User) -> int:
    """Whose upload and stream allowances a request uses: the person an agent acts for, else the caller itself.

    A person's own key or browser session is the person; a service account's
    key working for a person is that person; an autonomous service account is
    itself. Read from the request's acting principal, so call it while the
    request is handled.
    """
    return acting_principal.person_acted_for(user.id) or user.id


async def take_stream_slot(user: User) -> Lease:
    """Take a stream slot of :func:`lease_subject` for a recording response; 429 ``media_streams_busy`` if full.

    It lasts :data:`UNHELD_SECONDS` until the response holds it, so a request
    that fails before its response runs gives the slot back soon.
    """
    return await take(STREAMS, lease_subject(user), ttl=UNHELD_SECONDS)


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
    """Let an upload in before its body is read, holding the caller's and the instance's upload slots for the block.

    The caller's slot is :func:`lease_subject`'s: an agent uses its person's.

    Free space for the declared body (the largest allowed body when none is
    declared), then the concurrent caps (the user's, then the instance's),
    then the quota for the smallest file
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
    async with upload_slot(lease_subject(user)):
        room = await quota_room(session, meeting)
        check_room(room, max((declared or 0) - MEETING_MEDIA_UPLOAD_OVERHEAD_BYTES, 1))
        yield Admission(room=room)
