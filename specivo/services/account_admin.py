"""An administrator makes an account, and the audit row of every change an administrator makes to one.

Shared by the admin API and the pages that make a service account on the way
(the bot of a chat source). Who may do it is the caller's to check.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from specivo.core.email_address import email_taken_by
from specivo.core.exceptions import ConflictError
from specivo.core.i18n import gettext as _
from specivo.models.user import User
from specivo.services.audit_best_effort import best_effort_audit
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

_audit = SecurityAuditService()
#: The indexes that keep a login and an address to one account.
_UNIQUE = ("uq_users_login_ci", "uq_users_email_ci")


async def audit_account_change(
    session: AsyncSession, request: Request | None, admin: User, action: str, target: User, **extra: int | str
) -> None:
    """Audit an administrator's change to an account; a failed write is logged and never undoes the change."""
    async with best_effort_audit(session, action, user_id=admin.id, target_user_id=target.id):
        await _audit.log_event(
            session=session,
            event_type=AuditEvent.MEMBER_CHANGE,
            user_id=admin.id,
            details={"action": action, "target_user_id": target.id, "target_login": target.login, **extra},
            request=request,
        )


def _taken() -> ConflictError:
    return ConflictError(message=_("A user with this login or email already exists"))


async def add_account(session: AsyncSession, account: User, admin: User, request: Request | None = None) -> User:
    """Store the new *account* and audit it; 409 when its login or address is taken."""
    taken = await session.scalar(
        select(User.id)
        .where(or_(func.lower(User.login) == account.login.lower(), email_taken_by(User.email, account.email)))
        .limit(1)
    )
    if taken is not None:
        raise _taken()
    try:
        async with session.begin_nested():
            session.add(account)
    except IntegrityError as exc:  # the same form sent twice: the other one was faster
        if not any(f'"{name}"' in str(exc.orig) for name in _UNIQUE):
            raise
        raise _taken() from None
    await session.refresh(account)
    await audit_account_change(session, request, admin, "user_created", account)
    return account
