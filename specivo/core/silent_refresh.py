"""Silent refresh of a browser session whose access token expired."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import AppError
from specivo.core.redis import SERVICE_BUSY

if TYPE_CHECKING:
    from specivo.models.user import User

logger = logging.getLogger(__name__)


async def try_silent_refresh(request: Request, db: AsyncSession) -> User | None:
    """Attempt a silent JWT refresh using the ``refresh_token`` cookie.

    Returns the refreshed ``User`` and stores the new tokens on
    ``request.state.refreshed_tokens`` so ``TokenRefreshMiddleware`` can
    attach ``Set-Cookie`` headers to the outgoing response.

    Returns ``None`` when:
    - no ``refresh_token`` cookie is present
    - the refresh token is expired/invalid/revoked, or the session cannot be
      renewed (``AuthService.refresh`` refuses with an ``AppError``)

    Any other error (the database, a bug) propagates: the request fails, never reads as signed out.
    So does a full Redis pool (``service_busy``, 503).

    A refusal rolls the session back (undoing the claim of the old refresh
    row), so this must run before the request loads or changes ORM objects:
    authentication is the first thing a request does.

    This helper is only meaningful for cookie-based sessions.  Callers on
    the ``Authorization: Bearer`` path (JWT or API key) should not invoke
    it — those clients manage their own tokens.
    """
    refresh_token_raw = request.cookies.get("refresh_token")
    if not refresh_token_raw:
        return None

    from specivo.core.remember_claim import remember_claim
    from specivo.services.auth_service import AuthService

    # Carry forward the "remember me" preference from the (expired) access token.
    remember = remember_claim(request.cookies.get("access_token"))

    try:
        access_token, new_refresh_token, refreshed_user = await AuthService().refresh(
            session=db,
            refresh_token_raw=refresh_token_raw,
            remember=remember,
        )
    except AppError as exc:
        # Undo the claim of the old row: a refusal for a passing reason (Redis
        # down) must not end the session when the request commits. Revocations
        # that must stand were committed by the refresh itself.
        await db.rollback()
        if exc.code == SERVICE_BUSY:
            raise  # busy, not refused: the request fails with 503, never reads as signed out
        logger.debug("Silent token refresh refused: %s", exc.code)
        return None

    from specivo.core.browser_binding import renewed_binding

    request.state.refreshed_tokens = {
        "access_token": access_token,
        "refresh_token": new_refresh_token,
        "remember": remember,
        # Renewed only for a browser that already holds it (specivo.core.browser_binding).
        "browser_binding": renewed_binding(request, access_token),
    }
    return refreshed_user
