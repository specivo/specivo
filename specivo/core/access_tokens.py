"""Reading the access JWT a request carries: its session, without authenticating it.

``specivo.core.security`` authenticates a request; the helpers here only read
which access token and which session (``sid``) it came with, for callers that
spare or key something to a session, or check it again later in a long request
(``specivo.services.request_credentials``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import jwt
from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.constants import API_KEY_PREFIX, JWT_ALGORITHM
from specivo.core.utils import utcnow


@dataclass(frozen=True, slots=True)
class AccessTokenClaims:
    """What an access JWT this instance signed names, as read by :func:`access_token_claims`."""

    user_id: int | None
    token_id: str | None  # ``jti``, for the blocklist
    session_id: uuid.UUID | None  # ``sid``; None for a token minted before the claim existed
    expired: bool


@dataclass(frozen=True, slots=True)
class AccessTokenSession:
    """The session an access JWT names, as read by :func:`access_token_session`."""

    session_id: uuid.UUID
    user_id: int | None
    expired: bool


def access_token_claims(token: str | None) -> AccessTokenClaims | None:
    """The user, ``jti`` and session of an access JWT this instance signed, else ``None``.

    The signature is verified, so a forged token cannot name anything.
    Expiry is not enforced but reported: an expired token may be old or
    leaked, so a caller must not act on it alone (see
    ``AuthService.end_browser_session``).
    """
    if not token:
        return None
    try:
        payload = jwt.decode(
            token, get_settings().secret_key, algorithms=[JWT_ALGORITHM], options={"verify_exp": False}
        )
        sid = payload.get("sid")
        exp = payload.get("exp")
        # Same rule as PyJWT's own check (no leeway): expired once exp <= now.
        expired = not isinstance(exp, int | float) or exp <= utcnow().timestamp()
        sub = payload.get("sub")
        user_id = int(sub) if sub is not None and str(sub).isdigit() else None
        jti = payload.get("jti")
        return AccessTokenClaims(user_id, str(jti) if jti else None, uuid.UUID(str(sid)) if sid else None, expired)
    except jwt.InvalidTokenError, ValueError:
        return None


def access_token_session(token: str | None) -> AccessTokenSession | None:
    """The session (``sid``) of an access JWT this instance signed, else ``None``; see :func:`access_token_claims`."""
    claims = access_token_claims(token)
    if claims is None or claims.session_id is None:
        return None
    return AccessTokenSession(session_id=claims.session_id, user_id=claims.user_id, expired=claims.expired)


def request_access_token(request: Request) -> str | None:
    """The access JWT of this request, unverified: the silent refresh's, else the Bearer JWT, else the cookie."""
    refreshed = getattr(request.state, "refreshed_tokens", None)
    token: str | None = refreshed.get("access_token") if isinstance(refreshed, dict) else None
    if token is not None:
        return token
    header = request.headers.get("Authorization", "")
    bearer = header[len("Bearer ") :] if header.startswith("Bearer ") else ""
    return bearer if bearer and not bearer.startswith(API_KEY_PREFIX) else request.cookies.get("access_token")


async def request_session(request: Request, db: AsyncSession) -> tuple[int, uuid.UUID] | None:
    """``(user id, session id)`` of the session this request carries, or ``None`` (an API key, no session).

    Read from a live access token: the one the silent refresh just minted,
    else the ``Authorization: Bearer`` JWT, else the ``access_token`` cookie.
    The signature is verified and an expired token does not count. Without
    one, the session of the ``refresh_token`` cookie is used. Revocation is
    not checked here: callers use the answer to *spare* a session or to key
    something to it, never to authenticate.
    """
    found = access_token_session(request_access_token(request))
    if found is not None and not found.expired and found.user_id is not None:
        return found.user_id, found.session_id
    refresh_raw = request.cookies.get("refresh_token")
    if not refresh_raw:
        return None
    import hashlib

    from specivo.services.session_service import SessionService

    row = await SessionService().session_for_refresh_token(db, hashlib.sha256(refresh_raw.encode()).hexdigest())
    return (row[1], row[0]) if row is not None else None


async def request_session_id(request: Request, db: AsyncSession, user_id: int) -> uuid.UUID | None:
    """The session ``user_id`` made this request with (:func:`request_session`), or ``None``."""
    found = await request_session(request, db)
    return found[1] if found is not None and found[0] == user_id else None
