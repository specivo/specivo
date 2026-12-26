"""Copies of images from other sites: the store behind the ``copy`` mode of the external images setting.

One copy per URL, shared by every page that shows it. Its key is an HMAC of
the URL under a key derived for this use only (``external-image-copy``), so
nobody can name the copy of a URL without having read a page that holds it.

How a copy comes to be:

1. Rendering (sync, no database) points an image from a site that is not
   on the allowlist at ``/external-images/<key>/?u=<url>``.
2. That route, asked for a key it has no copy of, checks that the key is the
   HMAC of ``u`` and records the URL as ``pending`` (if the reader, the host
   and the instance are under their caps of waiting URLs); it answers 404
   meanwhile and never fetches itself.
3. Once a minute the beat dispatcher (:func:`dispatch_due`) hands the worker a
   small batch of due URLs (``EXTERNAL_IMAGE_COPY_BATCH``), so copies drain at
   a fixed rate and never crowd out mail and notifications on the shared
   worker. The worker downloads each image (:mod:`specivo.services.external_image_fetch`:
   SSRF checks on every hop, a byte cap, content sniffing), checks the storage
   quota under a lock, and writes the file under ``<attachments>/external-images/``.

A URL that failed for good (blocked address, not an image, too large) is not
tried again; a retryable failure (timeout, 5xx, 429) is retried a few times
with growing pauses (a ``Retry-After`` honoured up to an hour). Copies no reader asked for in :data:`SWEEP_AFTER_DAYS`
are deleted, but only once no issue, comment, wiki page, decision, version or
meeting text (current or in its history) or recurring task template names the
URL's host any more; references are counted from the texts themselves, not
from attachments.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import Text, and_, delete, func, literal, select, text, update
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from specivo.core.config import get_settings
from specivo.core.lock_namespaces import LockNamespace
from specivo.core.net_safety import Resolver
from specivo.core.utils import utcnow
from specivo.models.decision import Decision
from specivo.models.external_image_copy import ExternalImageCopy
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.meeting import Meeting
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.version import Version
from specivo.models.wiki import WikiContent
from specivo.services.audit_best_effort import best_effort_audit
from specivo.services.external_image_fetch import CopyStatus, FetchResult, fetch_image
from specivo.services.external_image_keys import is_key
from specivo.services.external_images import ExternalImagesMode, read_policy
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

logger = logging.getLogger(__name__)

STORE_SUBDIR = "external-images"
#: Tries of a URL whose failures are worth retrying, the first included.
MAX_ATTEMPTS = 4
#: Pause before the second try; each later one waits four times as long, at most a day.
FIRST_RETRY_SECONDS = 60
MAX_RETRY_SECONDS = 86400
#: How long an over-quota URL waits before the worker looks again.
OVER_QUOTA_RETRY = timedelta(days=1)
#: Longest ``Retry-After`` honoured; a site asking for more is tried again after this.
MAX_RETRY_AFTER_SECONDS = 3600
#: How long a dispatched try holds its row; a try lost on the way is dispatched again after it.
DISPATCH_HOLD = timedelta(minutes=5)
#: ``last_seen_at`` is written at most this often per copy.
SEEN_EVERY = timedelta(days=1)
SWEEP_AFTER_DAYS = 30
#: URLs waiting for a try now (due, or due within :data:`DISPATCH_HOLD`), past which new ones are not
#: recorded: in all, per reader and per host. Rows sleeping until a later retry do not count.
MAX_WAITING = 500
MAX_WAITING_PER_READER = 50
MAX_WAITING_PER_HOST = 100
#: The types a copy can have (sniffed from its bytes), with the file extension the route names it by.
IMAGE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
SWEEP_BATCH = 200
#: The nightly sweep stops starting batches after this long (its beat lock lasts 600 s).
SWEEP_BUDGET_SECONDS = 300.0
_RETRYABLE = frozenset({CopyStatus.FAILED, CopyStatus.RATE_LIMITED})


def store_dir() -> Path:
    return Path(get_settings().attachment_upload_dir) / STORE_SUBDIR


def copy_path(key: str) -> Path:
    """The file of a copy; *key* is checked hex, so it cannot leave the store directory."""
    if not is_key(key):
        raise ValueError("not a copy key")
    return store_dir() / key


def quota_bytes() -> int:
    return get_settings().external_image_copy_quota_mb * 1024 * 1024


def max_image_bytes() -> int:
    return get_settings().attachment_max_size_mb * 1024 * 1024


# ---------------------------------------------------------------------------
# The route's side: look up, record
# ---------------------------------------------------------------------------


async def find_copy(session: AsyncSession, key: str) -> ExternalImageCopy | None:
    return await session.scalar(select(ExternalImageCopy).where(ExternalImageCopy.key == key))


async def request_copy(session: AsyncSession, key: str, url: str, requester: str) -> bool:
    """Record *url* as wanted (``pending``, due now); True when it was not recorded before.

    The dispatcher picks it up within a minute; nothing is queued from here.
    """
    now = utcnow()
    inserted = await session.scalar(
        insert(ExternalImageCopy)
        .values(
            key=key,
            url=url,
            host=_host(url),
            requester=requester[:80],
            status=CopyStatus.PENDING.value,
            next_attempt_at=now,
            last_seen_at=now,
        )
        .on_conflict_do_nothing(index_elements=["key"])
        .returning(ExternalImageCopy.id)
    )
    return inserted is not None


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "")[:255]


_WAITING = (
    CopyStatus.PENDING.value,
    CopyStatus.OVER_QUOTA.value,
    *(status.value for status in _RETRYABLE),
)


async def room_for_new_url(session: AsyncSession, requester: str, url: str) -> bool:
    """Whether a URL seen for the first time may be recorded: under the caps of waiting URLs.

    Only rows waiting now count (due, or held by a dispatched try), never
    those sleeping until a later retry, so one slow site cannot use up the
    room. The per-reader and per-host caps keep one reader, or one site, from
    using up the instance's.
    """
    waiting = and_(
        ExternalImageCopy.status.in_(_WAITING),
        ExternalImageCopy.next_attempt_at <= utcnow() + DISPATCH_HOLD,
    )
    row = (
        await session.execute(
            select(
                func.count(),
                func.count().filter(ExternalImageCopy.requester == requester),
                func.count().filter(ExternalImageCopy.host == _host(url)),
            ).where(waiting)
        )
    ).one()
    total, by_reader, by_host = (int(n) for n in row)
    return total < MAX_WAITING and by_reader < MAX_WAITING_PER_READER and by_host < MAX_WAITING_PER_HOST


async def dispatch_due(session: AsyncSession, limit: int) -> list[tuple[str, datetime]]:
    """Take up to *limit* due URLs, oldest first, for the worker; the caller commits, then queues them.

    Each is held for :data:`DISPATCH_HOLD` with a new ``next_attempt_at``,
    which the try must present (:func:`run_copy`): a try queued twice, or one
    whose hold ran out and was dispatched again, does nothing.
    """
    now = utcnow()
    rows = (
        await session.scalars(
            select(ExternalImageCopy)
            .where(ExternalImageCopy.status.in_(_WAITING), ExternalImageCopy.next_attempt_at <= now)
            .order_by(ExternalImageCopy.next_attempt_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).all()
    until = now + DISPATCH_HOLD
    for row in rows:
        row.next_attempt_at = until
    return [(row.key, until) for row in rows]


async def copy_unusable(session: AsyncSession, copy: ExternalImageCopy) -> bool:
    """A copy marked ``ok`` that cannot be served: its file is gone (removed by hand, or a sweep
    whose commit failed) or its stored type is not an image type.

    Sets it back to ``pending`` so it is copied again; True when the caller should queue that try.
    """
    if copy.content_type in IMAGE_EXTENSIONS and copy_path(copy.key).is_file():
        return False
    await session.execute(
        update(ExternalImageCopy)
        .where(ExternalImageCopy.id == copy.id)
        .values(
            status=CopyStatus.PENDING.value, next_attempt_at=utcnow(), attempts=0, byte_size=None, content_hash=None
        )
    )
    return True


async def mark_seen(session: AsyncSession, copy: ExternalImageCopy) -> None:
    """Note that a reader asked for *copy*, at most once per :data:`SEEN_EVERY`."""
    now = utcnow()
    if now - copy.last_seen_at >= SEEN_EVERY:
        await session.execute(update(ExternalImageCopy).where(ExternalImageCopy.id == copy.id).values(last_seen_at=now))


async def recent_failures(session: AsyncSession, limit: int = 20) -> list[ExternalImageCopy]:
    """The latest URLs that are not shown, for the settings page."""
    failed = [s.value for s in CopyStatus if s not in (CopyStatus.OK, CopyStatus.PENDING)]
    stmt = (
        select(ExternalImageCopy)
        .where(ExternalImageCopy.status.in_(failed))
        .order_by(ExternalImageCopy.updated_at.desc())
        .limit(limit)
    )
    return list((await session.scalars(stmt)).all())


async def stored_bytes(session: AsyncSession) -> int:
    total = await session.scalar(
        select(func.coalesce(func.sum(ExternalImageCopy.byte_size), 0)).where(
            ExternalImageCopy.status == CopyStatus.OK.value
        )
    )
    return int(total or 0)


@dataclass(frozen=True)
class FailureRow:
    """One image that was not copied, as the settings page lists it.

    ``source`` is host and path only: the query can carry a token.
    """

    source: str
    #: The :class:`CopyStatus` value; the template words it.
    status: str
    attempts: int


@dataclass(frozen=True)
class CopyOverview:
    """What the settings page shows about copies: storage used, the quota, the latest failures."""

    stored_bytes: int
    quota_bytes: int
    failures: list[FailureRow]


def _failure_row(row: ExternalImageCopy) -> FailureRow:
    parts = urlsplit(row.url)
    return FailureRow(f"{parts.hostname or ''}{parts.path}", row.status, row.attempts)


async def copy_overview(session: AsyncSession) -> CopyOverview:
    failures = [_failure_row(row) for row in await recent_failures(session)]
    return CopyOverview(await stored_bytes(session), quota_bytes(), failures)


# ---------------------------------------------------------------------------
# The worker's side: download, check the quota, store
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CopyOutcome:
    status: str
    #: Seconds until the worker should try again, when it should.
    retry_in: float | None = None


def _retry_seconds(attempts: int, asked: float | None) -> float:
    """The pause before the next try: growing with *attempts*, at least what the site asked (up to an hour)."""
    pause = FIRST_RETRY_SECONDS * 4 ** max(attempts - 1, 0)
    honoured = min(asked or 0, MAX_RETRY_AFTER_SECONDS)
    return float(min(max(pause, honoured), MAX_RETRY_SECONDS))


def _write_file(key: str, body: bytes) -> None:
    directory = store_dir()
    directory.mkdir(parents=True, exist_ok=True)
    partial = directory / f".{uuid.uuid4().hex}.part"
    try:
        with partial.open("wb") as out:
            out.write(body)
        os.replace(partial, copy_path(key))
    finally:
        partial.unlink(missing_ok=True)


async def _store(session: AsyncSession, row: ExternalImageCopy, result: FetchResult) -> CopyStatus:
    """Write the downloaded image if the quota still has room for it (checked under a lock)."""
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:namespace, 0)"),
        {"namespace": int(LockNamespace.EXTERNAL_IMAGE_COPY_QUOTA)},
    )
    if await stored_bytes(session) + len(result.body) > quota_bytes():
        return CopyStatus.OVER_QUOTA
    _write_file(row.key, result.body)
    row.content_type = result.content_type
    row.byte_size = len(result.body)
    row.content_hash = hashlib.sha256(result.body).hexdigest()
    return CopyStatus.OK


async def _download(
    url: str, room: int, *, transport: httpx.AsyncBaseTransport | None, resolver: Resolver | None
) -> tuple[CopyStatus, FetchResult | None]:
    if room <= 0:
        return CopyStatus.OVER_QUOTA, None
    limit = min(max_image_bytes(), room)
    result = await fetch_image(url, limit, transport=transport, resolver=resolver)
    if result.status is CopyStatus.TOO_LARGE and limit < max_image_bytes() and result.size_seen <= max_image_bytes():
        # Hit the quota's room, not the size limit: the image may fit once copies are swept.
        return CopyStatus.OVER_QUOTA, result
    return result.status, result


#: How long a claimed try keeps others away; past the fetch's own 30-second deadline.
CLAIM_SECONDS = 120


@dataclass(frozen=True)
class _Claim:
    """A claimed try; ``until`` and ``attempts`` together are the token the result must still match."""

    url: str
    until: datetime
    attempts: int
    room: int


async def _claim(session: AsyncSession, key: str, dispatched_until: datetime) -> _Claim | CopyOutcome | None:
    """Take the next try at *key*, counted at once, so a try that crashes still uses one up.

    None when there is nothing to do; a :class:`CopyOutcome` when the URL just
    ran out of tries (each one crashed before it could record its result).
    """
    row = await session.scalar(
        select(ExternalImageCopy)
        .where(ExternalImageCopy.key == key)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if row is None or row.status not in _WAITING or row.next_attempt_at != dispatched_until:
        return None  # stored, failed for good, or this dispatch is stale (a duplicate, or its hold ran out)
    if row.status != CopyStatus.OVER_QUOTA.value and row.attempts >= MAX_ATTEMPTS:
        row.status = CopyStatus.FAILED.value
        row.next_attempt_at = None
        row.last_error = "Every try stopped before it finished."
        await _audit_failure(session, row)
        return CopyOutcome(row.status)
    if row.status == CopyStatus.OVER_QUOTA.value:
        row.attempts = 0  # waiting for room is not a failed try: the tries start over
    row.attempts += 1
    row.next_attempt_at = utcnow() + timedelta(seconds=CLAIM_SECONDS)
    return _Claim(row.url, row.next_attempt_at, row.attempts, quota_bytes() - await stored_bytes(session))


async def run_copy(
    session: AsyncSession,
    key: str,
    dispatched_until: datetime,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: Resolver | None = None,
) -> CopyOutcome | None:
    """One try at copying the URL of *key*; None when there is nothing to do.

    Nothing happens while the setting is not in ``copy`` mode, for a copy that
    exists or failed for good, or for a dispatch that is not the current one
    (*dispatched_until* is the hold :func:`dispatch_due` gave it). The try
    is claimed and committed first; the download then runs with no
    transaction or row lock open, and its result is stored in a second
    transaction (which the caller commits) only if the claim still holds.
    """
    if (await read_policy(session)).mode is not ExternalImagesMode.COPY:
        return None
    claim = await _claim(session, key, dispatched_until)
    await session.commit()
    if not isinstance(claim, _Claim):
        return claim
    status, result = await _download(claim.url, claim.room, transport=transport, resolver=resolver)
    row = await session.scalar(
        select(ExternalImageCopy)
        .where(ExternalImageCopy.key == key)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None or row.next_attempt_at != claim.until or row.attempts != claim.attempts:
        return None  # swept, or taken over after the claim ran out
    if status is CopyStatus.OK and result is not None:
        status = await _store(session, row, result)
    was_over_quota = row.status == CopyStatus.OVER_QUOTA.value
    row.status = status.value
    note = result.error if result is not None and status is not CopyStatus.OK else _quota_note(status)
    row.last_error = note[:300] or None
    return await _schedule(session, row, status, result, was_over_quota=was_over_quota)


def _quota_note(status: CopyStatus) -> str:
    return "The storage quota for copied images is full." if status is CopyStatus.OVER_QUOTA else ""


async def _schedule(
    session: AsyncSession,
    row: ExternalImageCopy,
    status: CopyStatus,
    result: FetchResult | None,
    *,
    was_over_quota: bool = False,
) -> CopyOutcome:
    now = utcnow()
    if status is CopyStatus.OVER_QUOTA:
        row.next_attempt_at = now + OVER_QUOTA_RETRY
        if not was_over_quota:  # audited when it starts waiting for room, not every day it waits
            await _audit_failure(session, row)
        return CopyOutcome(status.value)
    if status is CopyStatus.OK:
        row.attempts = 0
    if result is not None and result.retryable and row.attempts < MAX_ATTEMPTS:
        pause = _retry_seconds(row.attempts, result.retry_after)
        row.next_attempt_at = now + timedelta(seconds=pause)
        return CopyOutcome(status.value, retry_in=pause)
    row.next_attempt_at = None
    if status is not CopyStatus.OK:
        if status in _RETRYABLE:
            row.status = CopyStatus.FAILED.value  # out of tries: failed for good
        await _audit_failure(session, row)
    return CopyOutcome(row.status)


async def _audit_failure(session: AsyncSession, row: ExternalImageCopy) -> None:
    """One audit row when a URL ends up not shown (the host only: the full URL may carry a token).

    Best effort: a failed audit insert must not roll back the try's result.
    """
    async with best_effort_audit(session, AuditEvent.EXTERNAL_IMAGE_COPY_FAILED.value, copy_id=row.id):
        await SecurityAuditService().log_event(
            session,
            AuditEvent.EXTERNAL_IMAGE_COPY_FAILED,
            resource_type="external_image_copy",
            resource_id=row.id,
            details={"host": urlsplit(row.url).hostname or "", "status": row.status, "attempts": row.attempts},
        )


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------


def _needle(url: str) -> str:
    """What the sweep looks for in texts: the host alone, lower case.

    Deliberately broad. The key is made from the URL after Markdown, the
    sanitizer and :func:`~specivo.services.external_images.external_target`
    have rewritten it (escapes such as ``a\\_b.png`` or ``&amp;`` resolved,
    backslashes turned into slashes), so a path or a full URL can be missing
    from a text that still shows the image. A copy is only deleted once no
    text names its host at all; keeping a few too many is the safe side.
    """
    return (urlsplit(url).hostname or url).lower()


#: Every text a page renders as Markdown, now or in its history.
_TEXT_COLUMNS: tuple[InstrumentedAttribute[Any], ...] = (
    Issue.description,
    Journal.notes,
    JournalDetail.old_value,
    JournalDetail.new_value,
    WikiContent.text,
    Decision.statement,
    Decision.rationale,
    Version.description,
    Meeting.agenda,
    Meeting.notes,
    Meeting.summary,
    RecurringPattern.template_description,
)


async def _still_held(session: AsyncSession, needles: list[str]) -> set[str]:
    """The *needles* some text still holds: one scan per text column for the whole batch.

    Each text is lowered once (the subquery is kept apart with ``OFFSET 0``),
    then matched against the needles still unaccounted for.
    """
    held: set[str] = set()
    for column in _TEXT_COLUMNS:
        wanted = [n for n in needles if n not in held]
        if not wanted:
            break
        body = select(func.lower(column).label("body")).where(column.is_not(None)).offset(0).subquery("texts")
        needle = func.unnest(literal(wanted, ARRAY(Text()))).column_valued("needle")
        stmt = select(needle).distinct().join(body, func.strpos(body.c.body, needle) > 0)
        held.update(await session.scalars(stmt))
    return held


async def _sweep_batch(session: AsyncSession, now: datetime, cutoff: datetime) -> tuple[int, int]:
    """One batch of the sweep, committed; (rows looked at, copies deleted)."""
    rows = (
        await session.execute(
            select(ExternalImageCopy.id, ExternalImageCopy.url)
            .where(ExternalImageCopy.last_seen_at < cutoff)
            .order_by(ExternalImageCopy.last_seen_at)
            .limit(SWEEP_BATCH)
        )
    ).all()
    held = await _still_held(session, sorted({_needle(url) for _id, url in rows}))
    kept = [copy_id for copy_id, url in rows if _needle(url) in held]
    gone = [copy_id for copy_id, url in rows if _needle(url) not in held]
    if kept:
        # Still held: counts as seen, so the next batch reaches other copies.
        await session.execute(update(ExternalImageCopy).where(ExternalImageCopy.id.in_(kept)).values(last_seen_at=now))
    keys: list[str] = []
    if gone:
        # The condition again: a reader or a worker may have touched a row since it was read.
        keys = list(
            await session.scalars(
                delete(ExternalImageCopy)
                .where(ExternalImageCopy.id.in_(gone), ExternalImageCopy.last_seen_at < cutoff)
                .returning(ExternalImageCopy.key)
            )
        )
    await session.commit()
    for key in keys:
        # After the commit: a file whose row survives is copied again (see :func:`copy_unusable`).
        copy_path(key).unlink(missing_ok=True)
    return len(rows), len(keys)


async def sweep_unused_copies(
    session: AsyncSession, now: datetime | None = None, *, budget_seconds: float = SWEEP_BUDGET_SECONDS
) -> int:
    """Delete copies nobody asked for in :data:`SWEEP_AFTER_DAYS` whose host no text names any more.

    Works in committed batches of :data:`SWEEP_BATCH` until none is left or
    *budget_seconds* have passed (the rest waits for the next night); returns
    how many were deleted. A copy some text still names stays, however long
    nobody looked at it.
    """
    now = now or utcnow()
    cutoff = now - timedelta(days=SWEEP_AFTER_DAYS)
    started = time.monotonic()
    deleted = 0
    while time.monotonic() - started < budget_seconds:
        looked_at, gone = await _sweep_batch(session, now, cutoff)
        deleted += gone
        if looked_at < SWEEP_BATCH:
            break
    return deleted
