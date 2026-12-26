"""``deliver()``: the checks every mail source runs before :func:`~specivo.services.inbound_mail.intake.accept`.

First a delivery slot: at most ``MAIL_IN_DELIVERY_CONCURRENCY`` deliveries
run at once in one process. One more waits for a slot at most
:data:`QUOTA_LOCK_WAIT_MS`, before it opens a transaction, so a waiter holds
no database connection; then it is refused as temporary
(:class:`StorageBusyError`). Deliveries from many addresses at once cannot
use up the connection pool, whatever the per-address limits allow.

Then, in order, each read again from the database (or Valkey) for every
message, so a switch an administrator flips takes effect at the next
message, not at the next poll or the next process start:

1. Incoming mail is on (``mail_in.enabled``). While it is off nothing is
   stored, so no backlog of ``received`` rows waits to be processed the
   moment it is switched on: :class:`MailInOffError`.
2. The source still exists and is active: :class:`SourceUnavailableError`;
   and, for a caller that authenticated with the source's secret before
   reading the message, the secret is still the one it checked (not rotated
   meanwhile): :class:`SourceCredentialChangedError`.
3. The storage quota (``MAIL_IN_STORAGE_QUOTA_MB``, the raw files still kept),
   then the source's share of it (``mail_sources.storage_share_mb``; unset, an
   equal share among the active sources), so one source cannot fill the
   storage for every other: :class:`StorageFullError` (:class:`SourceShareFullError`).
   A message over the size cap, and a redelivery of bytes already stored,
   store nothing and are never refused for it. The check and the store are
   serialised by a transaction-level advisory lock held until ``accept()``
   commits, so deliveries that run at once cannot all pass the same total; a
   delivery that cannot take it within :data:`QUOTA_LOCK_WAIT_MS`
   is refused as temporary (:class:`StorageBusyError`), so waiting deliveries
   cannot tie up the connection pool.
4. The source's hourly budget (``MAIL_IN_SOURCE_MESSAGES_PER_HOUR``): every
   delivery that got this far counts, a redelivery included (a source that
   keeps sending the same message is still a source sending too much). Kept in
   Valkey; without Valkey, or with ``RATE_LIMIT_ENABLED`` off, it is not
   enforced. :class:`SourceBudgetError`.

The first two are final for this delivery; the last two are temporary
(:attr:`DeliveryRefusedError.temporary`): the origin keeps the message and
tries again later. Then ``accept()``, which commits. A refusal leaves the
transaction open (with the quota lock, when taken): the caller rolls back.

Call it on a session with no other pending work and no open transaction, as
``accept()``: an open (empty) transaction is ended before the wait for a slot,
the source row is read again with ``populate_existing``, and ``accept()``
commits whatever else the session holds. A poller keeps its own bookkeeping (a source's state,
its UID cursor) in a session of its own.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import weakref
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.lock_namespaces import LockNamespace
from specivo.core.rate_limit import RateLimiter
from specivo.models.inbound_mail import InboundMessage, MailSource
from specivo.services.inbound_mail.intake import Accepted, accept, max_message_bytes
from specivo.services.inbound_mail.settings import mail_in_enabled

logger = logging.getLogger(__name__)

_MB = 1024 * 1024
_HOUR = 3600
#: Valkey key prefix of the per-source budget (``rl:mail_in_source:<source id>``).
BUDGET_PREFIX = "mail_in_source"
#: The longest a delivery waits for the quota lock, in milliseconds: a burst of large messages must not tie up
#: the connection pool while each waits for the others to store theirs.
QUOTA_LOCK_WAIT_MS = 5000
#: SQLSTATE ``lock_not_available``: ``lock_timeout`` ran out.
_LOCK_NOT_AVAILABLE = "55P03"


class DeliveryRefusedError(Exception):
    """A delivery refused before anything was stored."""

    #: Machine code of the refusal.
    reason = "refused"
    #: True when the origin should keep the message and try again later.
    temporary = False


class MailInOffError(DeliveryRefusedError):
    """Incoming mail is switched off for the instance."""

    reason = "disabled"


class SourceUnavailableError(DeliveryRefusedError):
    """The source was switched off or deleted."""

    reason = "inactive_source"


class SourceCredentialChangedError(DeliveryRefusedError):
    """The source's secret changed after the caller was checked against it."""

    reason = "secret_changed"


class SourceBudgetError(DeliveryRefusedError):
    """The source delivered its hourly budget of messages."""

    reason = "source_budget"
    temporary = True

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"source budget spent; retry in {retry_after}s")
        self.retry_after = retry_after


class StorageBusyError(DeliveryRefusedError):
    """No delivery slot, or the quota lock, came free within :data:`QUOTA_LOCK_WAIT_MS`."""

    reason = "storage_busy"
    temporary = True


class StorageFullError(DeliveryRefusedError):
    """Storing the message would pass the storage quota."""

    reason = "storage_full"
    temporary = True


class SourceShareFullError(StorageFullError):
    """Storing the message would pass the source's share of the storage quota."""

    reason = "source_share_full"


#: The delivery slots of each event loop (a Celery task runs on a loop of its own): its size and semaphore.
_SLOTS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]] = (
    weakref.WeakKeyDictionary()
)


def delivery_slots() -> asyncio.Semaphore:
    """This event loop's delivery slots (``MAIL_IN_DELIVERY_CONCURRENCY``)."""
    loop = asyncio.get_running_loop()
    size = get_settings().mail_in_delivery_concurrency
    held = _SLOTS.get(loop)
    if held is None or held[0] != size:
        held = (size, asyncio.Semaphore(size))
        _SLOTS[loop] = held
    return held[1]


@asynccontextmanager
async def _delivery_slot() -> AsyncIterator[None]:
    slots = delivery_slots()
    try:
        async with asyncio.timeout(QUOTA_LOCK_WAIT_MS / 1000):
            await slots.acquire()
    except TimeoutError:
        logger.warning("Incoming mail: every delivery slot is busy; the delivery waits for a retry")
        raise StorageBusyError("no delivery slot") from None
    try:
        yield
    finally:
        slots.release()


async def _fresh_source(session: AsyncSession, source_id: int, expected_secret: str | None) -> MailSource:
    stmt = select(MailSource).where(MailSource.id == source_id).execution_options(populate_existing=True)
    source = (await session.execute(stmt)).scalar_one_or_none()
    if source is None or not source.is_active:
        raise SourceUnavailableError(f"mail source {source_id} is not active")
    if expected_secret is not None and source.secret != expected_secret:
        raise SourceCredentialChangedError(f"mail source {source_id} has a new secret")
    return source


async def _spend_budget(source_id: int) -> None:
    settings = get_settings()
    if not settings.rate_limit_enabled:
        return
    limiter = RateLimiter(BUDGET_PREFIX, settings.mail_in_source_messages_per_hour, _HOUR)
    allowed, _remaining, retry_after = await limiter.check(str(source_id))
    if not allowed:
        logger.warning("Mail source %d spent its hourly budget; deliveries wait %ds", source_id, retry_after)
        raise SourceBudgetError(retry_after)


async def stored_bytes(session: AsyncSession) -> int:
    """The size of the raw files still kept, by their rows."""
    total = await session.scalar(
        select(func.coalesce(func.sum(InboundMessage.raw_size), 0)).where(InboundMessage.raw_path.is_not(None))
    )
    return int(total or 0)


async def _already_stored(session: AsyncSession, raw: bytes) -> bool:
    digest = await asyncio.to_thread(lambda: hashlib.sha256(raw).hexdigest())
    found = await session.scalar(select(InboundMessage.id).where(InboundMessage.raw_sha256 == digest).limit(1))
    return found is not None


async def _take_quota_lock(session: AsyncSession) -> None:
    """The quota lock for this transaction, waiting at most :data:`QUOTA_LOCK_WAIT_MS`; else :class:`StorageBusyError`.

    The wait applies to this one statement: the transaction's own ``lock_timeout`` is put back afterwards.
    """
    previous = await session.scalar(select(func.current_setting("lock_timeout")))
    await session.execute(select(func.set_config("lock_timeout", f"{int(QUOTA_LOCK_WAIT_MS)}ms", True)))
    try:
        await session.execute(select(func.pg_advisory_xact_lock(int(LockNamespace.MAIL_IN_STORAGE_QUOTA), 0)))
    except DBAPIError as exc:
        code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
        if code == _LOCK_NOT_AVAILABLE:
            logger.warning("Incoming mail: the storage quota lock is busy; the delivery waits for a retry")
            raise StorageBusyError("quota lock busy") from None
        raise
    await session.execute(select(func.set_config("lock_timeout", str(previous), True)))


async def source_stored_bytes(session: AsyncSession, source_id: int) -> int:
    """The size of the raw files still kept for mail from source *source_id*."""
    total = await session.scalar(
        select(func.coalesce(func.sum(InboundMessage.raw_size), 0)).where(
            InboundMessage.raw_path.is_not(None), InboundMessage.source_id == source_id
        )
    )
    return int(total or 0)


async def source_share_bytes(session: AsyncSession, source: MailSource) -> int:
    """The raw mail *source* may keep: its own share, else an equal share of the quota among active sources."""
    if source.storage_share_mb is not None:
        return source.storage_share_mb * _MB
    active = await session.scalar(select(func.count()).select_from(MailSource).where(MailSource.is_active.is_(True)))
    return get_settings().mail_in_storage_quota_mb * _MB // max(int(active or 0), 1)


async def _check_quota(session: AsyncSession, raw: bytes, size: int | None, source: MailSource | None) -> None:
    """Refuse when storing *raw* would pass the quota or the source's share; holds the quota lock until the end."""
    if max(len(raw), size or 0) > max_message_bytes():
        return  # recorded as too large from its headers; nothing is stored
    await _take_quota_lock(session)
    if await _already_stored(session, raw):
        return  # a redelivery: accept() stores nothing
    quota = get_settings().mail_in_storage_quota_mb * _MB
    if await stored_bytes(session) + len(raw) > quota:
        logger.warning("Incoming mail storage is at its quota (MAIL_IN_STORAGE_QUOTA_MB); deliveries wait")
        raise StorageFullError("storage quota reached")
    if source is not None and await source_stored_bytes(session, source.id) + len(raw) > await source_share_bytes(
        session, source
    ):
        logger.warning("Mail source %d is at its storage share; its deliveries wait", source.id)
        raise SourceShareFullError("source storage share reached")


async def deliver(
    session: AsyncSession,
    raw: bytes,
    *,
    source_id: int | None,
    envelope_from: str | None = None,
    envelope_to: Sequence[str] = (),
    expected_secret: str | None = None,
    size: int | None = None,
    trust_auth_results: bool = False,
) -> Accepted:
    """Run the delivery checks (module docstring), then :func:`accept` *raw*. Commits.

    *source_id* is None for a file fed in by hand (no source, no budget);
    *trust_auth_results* then says whether its ``Authentication-Results``
    headers are read (a source's own setting applies otherwise).
    *expected_secret* is the source's stored secret (the ``secret_box`` token)
    as it was when the caller was checked against it, for a caller that read
    the message after that. *size* is the whole message's size when *raw*
    holds only its header block (a message over the cap, see ``accept()``).
    Raises a :class:`DeliveryRefusedError` with
    nothing stored, or what ``accept()`` raises when storing failed.
    """
    if session.in_transaction():
        await session.commit()  # empty by contract: give the connection back before waiting for a slot
    async with _delivery_slot():
        if not await mail_in_enabled(session):
            raise MailInOffError("incoming mail is off")
        source: MailSource | None = None
        if source_id is not None:
            source = await _fresh_source(session, source_id, expected_secret)
        await _check_quota(session, raw, size, source)
        if source is not None:
            await _spend_budget(source.id)
        return await accept(
            session,
            raw,
            source=source,
            envelope_from=envelope_from,
            envelope_to=envelope_to,
            size=size,
            trust_auth_results=trust_auth_results,
        )
