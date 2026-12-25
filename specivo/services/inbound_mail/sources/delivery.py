"""``deliver()``: the checks every mail source runs before :func:`~specivo.services.inbound_mail.intake.accept`.

In order, each read again from the database (or Valkey) for every message, so
a switch an administrator flips takes effect at the next message, not at the
next poll or the next process start:

1. Incoming mail is on (``mail_in.enabled``). While it is off nothing is
   stored, so no backlog of ``received`` rows waits to be processed the
   moment it is switched on: :class:`MailInOffError`.
2. The source still exists and is active: :class:`SourceUnavailableError`.
3. The source's hourly budget (``MAIL_IN_SOURCE_MESSAGES_PER_HOUR``, every
   delivery counted, duplicates included): :class:`SourceBudgetError`. Kept
   in Valkey; without Valkey the budget is not enforced (the limiter fails
   open, and without Valkey no message is processed anyway).
4. The storage quota (``MAIL_IN_STORAGE_QUOTA_MB``, the raw files still kept):
   :class:`StorageFullError`. A message over the size cap stores nothing, so it
   is never refused for the quota.

The first two are final for this delivery; the last two are temporary
(:attr:`DeliveryRefusedError.temporary`): the origin keeps the message and
tries again later. Then ``accept()``, which commits.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.rate_limit import RateLimiter
from specivo.models.inbound_mail import InboundMessage, MailSource
from specivo.services.inbound_mail.intake import Accepted, accept, max_message_bytes
from specivo.services.inbound_mail.settings import mail_in_enabled

logger = logging.getLogger(__name__)

_MB = 1024 * 1024
_HOUR = 3600
#: Valkey key prefix of the per-source budget (``rl:mail_in_source:<source id>``).
BUDGET_PREFIX = "mail_in_source"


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


class SourceBudgetError(DeliveryRefusedError):
    """The source delivered its hourly budget of messages."""

    reason = "source_budget"
    temporary = True

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"source budget spent; retry in {retry_after}s")
        self.retry_after = retry_after


class StorageFullError(DeliveryRefusedError):
    """Storing the message would pass the storage quota."""

    reason = "storage_full"
    temporary = True


async def _fresh_source(session: AsyncSession, source_id: int) -> MailSource:
    stmt = select(MailSource).where(MailSource.id == source_id).execution_options(populate_existing=True)
    source = (await session.execute(stmt)).scalar_one_or_none()
    if source is None or not source.is_active:
        raise SourceUnavailableError(f"mail source {source_id} is not active")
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


async def _check_quota(session: AsyncSession, size: int) -> None:
    if size > max_message_bytes():
        return  # recorded as too large from its headers; nothing is stored
    quota = get_settings().mail_in_storage_quota_mb * _MB
    if await stored_bytes(session) + size > quota:
        logger.warning("Incoming mail storage is at its quota (MAIL_IN_STORAGE_QUOTA_MB); deliveries wait")
        raise StorageFullError("storage quota reached")


async def deliver(
    session: AsyncSession,
    raw: bytes,
    *,
    source: MailSource | None,
    envelope_from: str | None = None,
    envelope_to: Sequence[str] = (),
) -> Accepted:
    """Run the delivery checks (module docstring), then :func:`accept` *raw*. Commits.

    *source* is None for a file fed in by hand (no source, no budget). Raises a
    :class:`DeliveryRefusedError` with nothing stored, or what ``accept()``
    raises when storing failed.
    """
    if not await mail_in_enabled(session):
        raise MailInOffError("incoming mail is off")
    fresh: MailSource | None = None
    if source is not None:
        fresh = await _fresh_source(session, source.id)
        await _spend_budget(fresh.id)
    await _check_quota(session, len(raw))
    return await accept(session, raw, source=fresh, envelope_from=envelope_from, envelope_to=envelope_to)
