"""Reply tombstones: the replay record of a reply after the log retention deleted its message row.

A reply is stopped from posting twice by its dedupe key (issue and
``Message-ID``, per reply address owner) kept in the message row's
``details["reply_dedupe_key"]``. The row goes after ``MAIL_IN_LOG_RETENTION_DAYS``;
the reply address may still be valid then (the token lifetime, or never
expiring). So when the purge deletes such a row it keeps a tombstone (handler,
sender user, dedupe key, ``processed_at``; nothing from the mail), and the
handler checks tombstones too. The current lifetime cannot bound retention:
changing it to 0 later can make any previously issued address valid again.
Keep the replay record until the account is deleted.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.inbound_mail import InboundMessage, InboundReplyTombstone

#: The ``details`` key a handler records its dedupe key under.
DEDUPE_KEY = "reply_dedupe_key"
#: Days added to the token lifetime: a token works to the end of its issue day (UTC) plus the
#: lifetime, and the reply may have been processed up to a day after it was issued (clock skew).
TOKEN_MARGIN_DAYS = 2


async def keep_for(session: AsyncSession, message_ids: Sequence[int]) -> int:
    """Keep the replay records of the given inbound messages. Return how many were inserted."""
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
    )
    stmt = (
        pg_insert(InboundReplyTombstone)
        .from_select(["handler", "sender_user_id", "dedupe_key", "processed_at"], source)
        .on_conflict_do_nothing(constraint="uq_inbound_reply_tombstones_handler_sender_key")
        .returning(InboundReplyTombstone.id)
    )
    return len((await session.execute(stmt)).scalars().all())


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
