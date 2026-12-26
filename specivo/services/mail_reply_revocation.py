"""Revoke reply addresses after identity changes, deactivation and account recovery.

A lock does not advance the reply epoch. The handler checks account status at
processing time, so previously issued addresses work again after unlocking.
"""

from fastapi import Request
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from specivo.core.i18n import gettext as _
from specivo.models.user import User
from specivo.services.anonymous_user_service import refuse_system_user
from specivo.services.browser_session import require_browser_session
from specivo.services.calendar_feed_revocation import ensure_admin_session
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService


async def bump_mail_reply_epoch(db: AsyncSession, user_id: int) -> None:
    """Increment the stored epoch atomically and refresh it on any loaded owner."""
    epoch = await db.scalar(
        update(User)
        .where(User.id == user_id)
        .values(mail_reply_epoch=User.mail_reply_epoch + 1)
        .returning(User.mail_reply_epoch)
        .execution_options(synchronize_session=False)
    )
    owner = db.identity_map.get(db.identity_key(User, user_id))
    if owner is not None and epoch is not None:
        set_committed_value(owner, "mail_reply_epoch", epoch)


async def revoke_mail_reply_addresses(
    db: AsyncSession, target: User, actor: User, request: Request | None = None
) -> None:
    """Revoke addresses for oneself or as a signed-in administrator, with an audit event."""
    refuse_system_user(target)
    message = _("Revoking reply addresses needs a signed-in session.")
    if actor.id == target.id:
        require_browser_session(actor.id, message, in_request=False)
    else:
        ensure_admin_session(actor, message)
    await bump_mail_reply_epoch(db, target.id)
    await SecurityAuditService().log_event(
        db,
        AuditEvent.MAIL_REPLY_ADDRESSES_REVOKED,
        user_id=actor.id,
        resource_type="user",
        resource_id=target.id,
        request=request,
    )
