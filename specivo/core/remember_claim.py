"""The "remember me" claim of an access token, read by the refresh paths."""

from __future__ import annotations

import jwt

from specivo.core.config import get_settings


def remember_claim(access_token: str | None) -> bool:
    """The ``rem`` ("remember me") claim of an access JWT this instance signed; ``True`` when absent.

    The token may be expired (the normal case during a refresh), so expiry is
    not checked. A missing, foreign or unreadable token, or one that predates
    the claim, reads as ``True`` (a persistent session, the old behaviour).
    """
    from specivo.core.security import JWT_ALGORITHM

    if not access_token:
        return True
    try:
        payload = jwt.decode(
            access_token, get_settings().secret_key, algorithms=[JWT_ALGORITHM], options={"verify_exp": False}
        )
    except jwt.InvalidTokenError:
        return True
    return bool(payload.get("rem", True))
