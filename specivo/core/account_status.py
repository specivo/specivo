"""Which accounts may act, per way of signing in: one rule each, shared by sign-in and later re-checks.

Account states (``ck_users_status``): ``active``, ``locked``,
``pending_verification``, ``deactivated``. System accounts (the anonymous
user, ``$git`` and other ``$`` principals) never sign in.

- **A session** (browser cookie or bearer access token): only ``active``.
  ``locked`` (brute-force protection) and ``pending_verification`` are
  refused with their own codes.
- **An API key**: every state but ``deactivated``. Locking targets password
  sign-in, so a locked account keeps its keys; an unverified one too.

Authentication (``core.security.get_user_from_token``,
``ApiKeyService.authenticate``) and the checks repeated within a request
(``services.transcript_access``) call these, so the rules cannot drift.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _

if TYPE_CHECKING:
    from specivo.models.user import User

_SESSION_STATUS_CODES = {
    "deactivated": "auth_account_deactivated",
    "pending_verification": "auth_email_not_verified",
}


def require_session_account(user: User) -> None:
    """401 unless *user* may act through a session (see the module docstring)."""
    # Refused explicitly rather than through the anonymous user's deactivated status.
    if user.is_system_principal:
        raise AppError(code="auth_token_invalid", message="Invalid access token", status_code=401)
    if user.status == "locked":
        raise AppError(
            code="auth_account_locked", message="Account is locked. Contact an administrator.", status_code=401
        )
    if user.status != "active":
        raise AppError(
            code=_SESSION_STATUS_CODES.get(user.status, "auth_token_invalid"),
            message=f"Account is not active (status: {user.status})",
            status_code=401,
        )


def require_api_key_account(user: User) -> None:
    """401 unless *user* may act through an API key (see the module docstring)."""
    if user.is_system_principal or user.status == "deactivated":
        raise AppError(code="api_key_invalid", message=_("Invalid API key"), status_code=401)
