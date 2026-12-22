"""Revoking every calendar feed of a person at once.

A feed URL is a long-lived read credential, so it ends where a person's other credentials end:

- :func:`revoke_all_feeds` is called by every path that takes a person's access away or recovers
  an account: deactivation, the SCIM wipe of an unproven account, an IdP deprovisioning, an
  administrator's password reset (REST and CLI), expiring legacy passwords, a forced password
  change and "sign out everywhere". It writes no audit row of its own: each path puts the count
  in its own entry (``calendar_feeds_revoked``), as it does for sessions and API keys.
- :func:`admin_revoke_feeds` is an administrator revoking another person's feeds, all of them,
  from a signed-in session (an API key, REST or MCP, gets 403 ``api_key_not_allowed``). It is
  audited as ``calendar_feeds_revoked`` with the count, never a token.

A revoked feed's URL answers 404 from the next request on, like a feed its owner revoked.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import func, select

from specivo.core.exceptions import AppError, PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.models.calendar_feed import CalendarFeed
from specivo.services import acting_principal
from specivo.services.api_key_scope import is_global_admin
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User

#: ``details.reason`` of the administrator's revoke.
ADMIN_REVOKE_REASON = "admin"


async def revoke_all_feeds(session: AsyncSession, user_id: int) -> int:
    """Revoke every active feed of *user_id*; returns how many were revoked.

    The rows are locked, so a feed created or rotated at the same moment is either revoked here or
    waits for this transaction. Their cached bodies are dropped; a body cached by a request that
    raced this one is never served, because the lookup reads ``revoked_at`` first.
    """
    from specivo.services.calendar_feed_delivery import drop_cache

    feeds = list(
        (
            await session.execute(
                select(CalendarFeed)
                .where(CalendarFeed.user_id == user_id, CalendarFeed.revoked_at.is_(None))
                .order_by(CalendarFeed.id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not feeds:
        return 0
    now = utcnow()
    for feed in feeds:
        feed.revoked_at = now
    await session.flush()
    for feed in feeds:
        await drop_cache(feed)
    return len(feeds)


async def count_active_feeds(session: AsyncSession, user_id: int) -> int:
    """How many active feeds *user_id* has (for the admin user page)."""
    return int(
        await session.scalar(
            select(func.count())
            .select_from(CalendarFeed)
            .where(CalendarFeed.user_id == user_id, CalendarFeed.revoked_at.is_(None))
        )
        or 0
    )


async def admin_revoke_feeds(session: AsyncSession, target: User, actor: User, request: Request | None = None) -> int:
    """Revoke every feed of *target* as administrator *actor*; returns the count. Always audited.

    403 for anyone who is not an instance administrator in this call, and 403
    ``api_key_not_allowed`` through an API key (REST or MCP): the routes take a signed-in session
    only, and this check keeps any other caller to the same rule.
    """
    if not is_global_admin(actor):
        raise PermissionDeniedError("Admin access required")
    if acting_principal.through_key(actor.id):
        raise AppError(
            code="api_key_not_allowed",
            message=_("Revoking another person's calendar feeds needs a signed-in session; API keys cannot do it."),
            status_code=403,
        )
    count = await revoke_all_feeds(session, target.id)
    await SecurityAuditService().log_event(
        session,
        AuditEvent.CALENDAR_FEEDS_REVOKED,
        user_id=actor.id,
        resource_type="user",
        resource_id=target.id,
        details={
            "reason": ADMIN_REVOKE_REASON,
            "target_user_id": target.id,
            "target_login": target.login,
            "count": count,
        },
        request=request,
    )
    return count
