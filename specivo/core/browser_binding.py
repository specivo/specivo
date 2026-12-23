"""The browser binding: proof that a request comes from the browser that signed in.

A login JWT alone is not a browser. The JSON sign-in and refresh return the
same token a browser keeps in its ``access_token`` cookie, and any GET hands
out a CSRF token, so a script that holds the token can replay it as the
cookie and pass a double-submit check. Acts reserved to a person at the
browser (``specivo.services.browser_session``) need
more: the ``browser_binding`` cookie.

The cookie is set only next to the auth cookies of a browser sign-in
(password or SSO) and is HttpOnly, so it never appears in a JSON body or to
page scripts. Its value is an HMAC of the session id (the ``sid`` claim,
which survives token rotation) under a key derived from ``SECRET_KEY``:
nothing that holds only the token can compute it, and it needs no storage.
Revoking the session ends it with the session's tokens. A refresh sets it
again (a fresh lifetime) only when the request already carried a valid one
for the same session (:func:`renewed_binding`); a refresh token sent in a
JSON body never yields one.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from typing import TYPE_CHECKING

from specivo.core.access_tokens import access_token_session
from specivo.core.config import get_settings

if TYPE_CHECKING:
    from starlette.requests import Request

BINDING_COOKIE = "browser_binding"
_LABEL = b"browser-binding-v1"
_LENGTH = 64  # hex SHA-256


def _key() -> bytes:
    return hmac.new(get_settings().secret_key.encode(), _LABEL, hashlib.sha256).digest()


def binding_for(session_id: uuid.UUID) -> str:
    """The binding cookie value of the session *session_id*."""
    return hmac.new(_key(), session_id.bytes, hashlib.sha256).hexdigest()


def is_bound(value: str | None, session_id: uuid.UUID | None) -> bool:
    """Whether *value* is the binding of the session *session_id* (constant-time; False without either)."""
    if not value or session_id is None or len(value) != _LENGTH or not value.isascii():
        return False  # compare_digest refuses non-ASCII text: a crafted cookie must not fail the request
    return hmac.compare_digest(value, binding_for(session_id))


def binding_for_token(access_token: str) -> str | None:
    """The binding of the session an access JWT this instance signed names, else None (no ``sid``)."""
    found = access_token_session(access_token)
    return binding_for(found.session_id) if found is not None else None


def renewed_binding(request: Request, new_access_token: str) -> str | None:
    """The binding to set again after a refresh: only when *request* carried a valid one for that session."""
    found = access_token_session(new_access_token)
    if found is None or not is_bound(request.cookies.get(BINDING_COOKIE), found.session_id):
        return None
    return binding_for(found.session_id)


def request_is_bound(request: Request, access_token: str) -> bool:
    """Whether *request* carries the binding of the session of *access_token* (the cookie's JWT)."""
    found = access_token_session(access_token)
    return found is not None and is_bound(request.cookies.get(BINDING_COOKIE), found.session_id)


def binding_cookie_header(value: str, *, max_age: int | None, secure: bool) -> tuple[bytes, bytes]:
    """A raw ``Set-Cookie`` header for the binding (``TokenRefreshMiddleware``), as ``set_auth_cookies`` sets it."""
    cookie = f"{BINDING_COOKIE}={value}; HttpOnly; SameSite=Lax; Path=/"
    cookie += (f"; Max-Age={max_age}" if max_age is not None else "") + ("; Secure" if secure else "")
    return b"set-cookie", cookie.encode()
