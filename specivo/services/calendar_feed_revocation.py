"""Revoking every calendar feed of a person at once.

A feed URL is a long-lived read credential, so it ends where a person's other credentials end:

- :func:`revoke_all_feeds` is called by every path that takes a person's access away or recovers
  an account: deactivation, the SCIM wipe of an unproven account, an IdP deprovisioning, an
  administrator's password reset (REST and CLI), expiring legacy passwords, a forced password
  change, the emailed "forgot password" reset, an email address change (by the person or an
  administrator), the person's own "sign out everywhere" and an administrator's "sign out
  everywhere" for them. It writes no audit row of its own: each path puts the count in its own
  entry (``calendar_feeds_revoked``), as it does for sessions and API keys.
- :func:`admin_revoke_feeds` is an administrator revoking another person's feeds, all of them,
  from a browser session (an API key, REST or MCP, or a login token gets 403 ``api_key_not_allowed``). It is
  audited as ``calendar_feeds_revoked`` with the count, never a token. The sessions stay: it is
  the answer to a leaked feed URL, where "sign out everywhere" answers a compromised account.
- :func:`ensure_admin_session` is the check both administrator actions share.

A revoked feed's URL answers 404 from the next request on, like a feed its owner revoked.

**No feed outlives the sweep.** :func:`revoke_all_feeds` locks the owner's row first, the lock
``CalendarFeedService.create`` takes before it inserts, and holds it until the transaction ends.
Every path calls it *before* it revokes the sessions or changes the account, in the same
transaction. So a creation either commits before the sweep reads the feeds (and is swept), or waits
for the whole revocation to commit and then finds its session revoked or the account unable to use
credentials, and is refused. Both sides take the owner's row first and a session's advisory lock
second, so they cannot deadlock with each other. The row lock is ``FOR NO KEY UPDATE``: it excludes
another sweep or creation (and a plain ``UPDATE`` of the row), but not the ``KEY SHARE`` lock an insert
referencing the user takes. A token refresh holds its session's advisory lock while it inserts a
``refresh_tokens`` row; with ``FOR UPDATE`` the sweep would wait for that insert while holding the
row, and the refresh's later advisory wait would close a cycle.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import func, select

from specivo.core.exceptions import PermissionDeniedError
from specivo.core.i18n import gettext as _
from specivo.core.utils import utcnow
from specivo.models.calendar_feed import CalendarFeed
from specivo.models.user import User
from specivo.services.api_key_scope import is_global_admin
from specivo.services.browser_session import require_browser_session
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession


#: ``details.reason`` of the administrator's revoke.
ADMIN_REVOKE_REASON = "admin"


async def revoke_all_feeds(session: AsyncSession, user_id: int) -> int:
    """Revoke every active feed of *user_id*; returns how many were revoked.

    Call it before revoking the account's sessions (see the module docstring): it locks the owner's
    row until the transaction ends, so no feed can be created meanwhile, then the feed rows, so a
    rotation at the same moment waits too. Their cached bodies are dropped; a body cached by a
    request that raced this one is never served, because the lookup reads ``revoked_at`` first.
    """
    from specivo.services.calendar_feed_delivery import drop_cache

    await lock_owner(session, user_id)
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


async def lock_owner(session: AsyncSession, user_id: int) -> None:
    """Lock *user_id*'s row (``FOR NO KEY UPDATE``) until the transaction ends: feeds are created and swept under it."""
    await session.execute(select(User.id).where(User.id == user_id).with_for_update(key_share=True))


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


def ensure_admin_session(actor: User, refusal: str) -> None:
    """Refuse *actor* unless it is an instance administrator acting from a browser session.

    403 for anyone who is not an administrator, 403 ``api_key_not_allowed`` (with *refusal* as the
    message) for a call through an API key, REST or MCP, or a login token
    (``specivo.services.browser_session``). The routes check the session already; this keeps any
    other caller of the service to the same rule.
    """
    if not is_global_admin(actor):
        raise PermissionDeniedError("Admin access required")
    require_browser_session(actor.id, refusal, in_request=False)


async def admin_revoke_feeds(session: AsyncSession, target: User, actor: User, request: Request | None = None) -> int:
    """Revoke every feed of *target* as administrator *actor*; returns the count. Always audited.

    403 for anyone who is not an instance administrator in this call, and 403
    ``api_key_not_allowed`` through an API key (REST or MCP) or a login token: the routes take a
    browser session only (``specivo.services.browser_session``), and this check keeps any
    other caller to the same rule.
    """
    ensure_admin_session(actor, _("Revoking another person's calendar feeds needs a signed-in browser session."))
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
