"""Revocation shared by account lifecycle flows and manual actions."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.i18n import gettext as _
from specivo.models.user import User
from specivo.services.anonymous_user_service import refuse_system_user
from specivo.services.browser_session import require_browser_session
from specivo.services.calendar_feed_revocation import ensure_admin_session
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService


async def bump_mail_reply_epoch(db: AsyncSession, user: User) -> None:
    """Increment against the stored value so concurrent revocations cannot lose a bump."""
    epoch = (
        await db.execute(select(User.mail_reply_epoch).where(User.id == user.id).with_for_update(key_share=True))
    ).scalar_one()
    user.mail_reply_epoch = epoch + 1


async def revoke_mail_reply_addresses(db: AsyncSession, target: User, actor: User) -> None:
    """Revoke addresses for oneself or as a signed-in administrator, with an audit event."""
    refuse_system_user(target)
    message = _("Revoking reply addresses needs a signed-in session.")
    if actor.id == target.id:
        require_browser_session(actor.id, message, in_request=False)
    else:
        ensure_admin_session(actor, message)
    await bump_mail_reply_epoch(db, target)
    await SecurityAuditService().log_event(
        db,
        AuditEvent.MAIL_REPLY_ADDRESSES_REVOKED,
        user_id=actor.id,
        resource_type="user",
        resource_id=target.id,
    )
