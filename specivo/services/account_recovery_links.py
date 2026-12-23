"""Ending the links an account can be taken over with: pending email changes and unused password resets.

A pending email-change link moves the account to another address, and a reset link sets a new
password. Whoever started one before a compromise was noticed must not be able to finish it
afterwards, so every compromise-recovery path ends both, in its own transaction: an emailed or
administrator's password reset, an administrator's "sign out everywhere", an email change. Callers
that also sweep calendar feeds call these after ``calendar_feed_revocation.revoke_all_feeds``, which
has locked the account's row.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.auth import EmailChangeToken, PasswordResetToken

#: ``invalidation_reason`` of an email-change link ended by a recovery path or a cancel.
CANCELLED_REASON = "cancelled"


def _rowcount(result: object) -> int:
    return int(getattr(result, "rowcount", 0) or 0)


async def invalidate_email_changes(db: AsyncSession, user_id: int, reason: str = CANCELLED_REASON) -> int:
    """End *user_id*'s live email-change link, if any; returns how many were ended (0 or 1)."""
    result = await db.execute(
        update(EmailChangeToken)
        .where(
            EmailChangeToken.user_id == user_id,
            EmailChangeToken.confirmed_at.is_(None),
            EmailChangeToken.invalidated_at.is_(None),
        )
        .values(invalidated_at=utcnow(), invalidation_reason=reason)
    )
    return _rowcount(result)


async def invalidate_password_resets(db: AsyncSession, user_id: int, *, now: datetime | None = None) -> int:
    """Mark every unused reset link of *user_id* used; returns how many were ended."""
    result = await db.execute(
        update(PasswordResetToken)
        .where(PasswordResetToken.user_id == user_id, PasswordResetToken.used_at.is_(None))
        .values(used_at=now or utcnow())
    )
    return _rowcount(result)
