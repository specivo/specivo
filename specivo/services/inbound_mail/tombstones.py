"""Reply tombstones: the replay record of a reply after the log retention deleted its message row.

A reply is stopped from posting twice by its dedupe key (issue and
``Message-ID``, per reply address owner) kept in the message row's
``details["reply_dedupe_key"]``. The row goes after ``MAIL_IN_LOG_RETENTION_DAYS``;
the reply address may still be valid then (the token lifetime, or never
expiring). So when the purge deletes such a row it keeps a tombstone (handler,
sender user, dedupe key, ``processed_at``; nothing from the mail), and the
handler checks tombstones too. A tombstone goes once ``mail_in.reply_token_ttl_days``
have passed since ``processed_at`` (the current setting: raising the lifetime
also lengthens how long older addresses work); with a lifetime of 0 it stays.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, Delete, and_, delete, func, select, true
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.inbound_mail import InboundMessage, InboundReplyTombstone

#: The ``details`` key a handler records its dedupe key under.
DEDUPE_KEY = "reply_dedupe_key"
#: Days added to the token lifetime: a token works to the end of its issue day (UTC) plus the
#: lifetime, and the reply may have been processed up to a day after it was issued (clock skew).
TOKEN_MARGIN_DAYS = 2


def _still_valid(processed_at: Any, ttl_days: int, now: datetime) -> ColumnElement[bool]:
    if ttl_days == 0:
        return true()
    valid: ColumnElement[bool] = processed_at > now - timedelta(days=ttl_days + TOKEN_MARGIN_DAYS)
    return valid


async def keep_for(session: AsyncSession, message_ids: Sequence[int], *, ttl_days: int, now: datetime) -> int:
    """Write a tombstone for each row of *message_ids* whose reply address may still be valid; returns how many."""
    dedupe_key = InboundMessage.details[DEDUPE_KEY].astext
    source = select(
        InboundMessage.handler,
        InboundMessage.sender_user_id,
        dedupe_key,
        InboundMessage.processed_at,
    ).where(
        InboundMessage.id.in_(message_ids),
        InboundMessage.handler.is_not(None),
        InboundMessage.sender_user_id.is_not(None),
        InboundMessage.processed_at.is_not(None),
        InboundMessage.details.has_key(DEDUPE_KEY),
        func.length(dedupe_key) == 64,
        _still_valid(InboundMessage.processed_at, ttl_days, now),
    )
    stmt = (
        pg_insert(InboundReplyTombstone)
        .from_select(["handler", "sender_user_id", "dedupe_key", "processed_at"], source)
        .on_conflict_do_nothing(constraint="uq_inbound_reply_tombstones_handler_sender_key")
        .returning(InboundReplyTombstone.id)
    )
    return len((await session.execute(stmt)).scalars().all())


def expired_statement(*, ttl_days: int, now: datetime, batch_size: int) -> Delete | None:
    """One batch of tombstones past the token lifetime, or None when they never expire (lifetime 0)."""
    if ttl_days == 0:
        return None
    batch = (
        select(InboundReplyTombstone.id)
        .where(InboundReplyTombstone.processed_at <= now - timedelta(days=ttl_days + TOKEN_MARGIN_DAYS))
        .order_by(InboundReplyTombstone.processed_at)
        .limit(batch_size)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    return delete(InboundReplyTombstone).where(InboundReplyTombstone.id.in_(batch))


async def tombstoned(session: AsyncSession, *, handler: str, sender_user_id: int, dedupe_key: str) -> bool:
    """Whether a reply with *dedupe_key* from *sender_user_id* was handled before its row was purged."""
    found = await session.scalar(
        select(InboundReplyTombstone.id)
        .where(
            and_(
                InboundReplyTombstone.handler == handler,
                InboundReplyTombstone.sender_user_id == sender_user_id,
                InboundReplyTombstone.dedupe_key == dedupe_key,
            )
        )
        .limit(1)
    )
    return found is not None
