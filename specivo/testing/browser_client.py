"""Test clients signed in the way a browser is, and the replay a script can do with a login token.

A browser session is the ``access_token`` cookie plus the ``browser_binding``
cookie its sign-in set (``specivo.core.browser_binding``), and every write
sends the CSRF token of the ``csrf_token`` cookie. :func:`sign_in_browser`
makes an ``https`` test client hold all of them in its cookie jar (the auth
cookies are ``Secure`` outside ``DEBUG``) and send the current CSRF token
with every request, as the page scripts do.

:func:`replayed_token_headers` is what a script holding only the login token
can send: the token as the cookie, and a CSRF token taken from a GET. Acts
reserved to a person at the browser refuse it.
"""

from __future__ import annotations

import secrets
import uuid
from typing import TYPE_CHECKING

from httpx import AsyncClient, Request, Response

from specivo.core.browser_binding import BINDING_COOKIE, binding_for
from specivo.core.config import get_settings
from specivo.testing.factories.user import TEST_PASSWORD

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User

BROWSER_BASE_URL = "https://test"
#: A GET any signed-in person may make; its response sets the CSRF cookie.
_CSRF_PAGE = "/api/v1/auth/sessions/"


def set_cookie_value(resp: Response, name: str) -> str | None:
    """The value of the cookie *name* that *resp* sets, else None."""
    for key, value in resp.headers.multi_items():
        if key.lower() == "set-cookie" and value.startswith(f"{name}="):
            return value.split("=", 1)[1].split(";")[0].strip()
    return None


async def sign_in_browser(client: AsyncClient, login: str, password: str = TEST_PASSWORD) -> str:
    """Sign *client* (base URL :data:`BROWSER_BASE_URL`) in as *login* through the sign-in form's call.

    The client keeps the session cookies and the browser binding in its jar
    and sends the CSRF token with every request from then on. Returns the
    access token.
    """
    assert str(client.base_url).startswith("https://"), "the auth cookies are Secure: use an https base URL"  # noqa: S101
    resp = await client.post("/api/v1/auth/login/", json={"login": login, "password": password})
    assert resp.status_code == 200, resp.text  # noqa: S101
    assert client.cookies.get(BINDING_COOKIE), "the sign-in set no browser binding"  # noqa: S101

    async def send_csrf_token(request: Request) -> None:
        token = client.cookies.get("csrf_token")
        if token and "x-csrf-token" not in request.headers:
            request.headers["x-csrf-token"] = token

    client.event_hooks["request"] = [*client.event_hooks["request"], send_csrf_token]
    csrf = await client.get(_CSRF_PAGE)
    assert csrf.status_code == 200, csrf.text  # noqa: S101
    return str(resp.json()["access_token"])


async def replayed_token_headers(client: AsyncClient, token: str) -> dict[str, str]:
    """Headers a script holding only *token* can send: the token as the cookie, a CSRF token from a GET.

    *client* must hold no session in its jar (a plain ``http`` test client).
    """
    cookie = f"access_token={token}"
    resp = await client.get(_CSRF_PAGE, headers={"Cookie": cookie})
    assert resp.status_code == 200, resp.text  # noqa: S101
    csrf = set_cookie_value(resp, "csrf_token")
    assert csrf, "the GET set no CSRF cookie"  # noqa: S101
    return {"Cookie": f"{cookie}; csrf_token={csrf}", "x-csrf-token": csrf}


def browser_cookies(user: User, session_id: uuid.UUID | None = None) -> dict[str, str]:
    """Cookies of a browser session of *user*, minted directly: a session token and its binding.

    For tests that sign a person in without the login call. Without
    *session_id* the session is new and has no refresh row: it cannot be
    refreshed, and services that recheck the session refuse it (use
    :func:`open_browser_session` for those).
    """
    from specivo.services.auth_service import _make_access_token

    sid = session_id or uuid.uuid4()
    token = _make_access_token(user, get_settings(), session_id=sid)
    return {"access_token": token, BINDING_COOKIE: binding_for(sid)}


async def open_browser_session(db: AsyncSession, user: User) -> dict[str, str]:
    """:func:`browser_cookies` of a live session of *user*: its refresh row is stored (and flushed)."""
    from specivo.services.auth_service import AuthService

    raw = secrets.token_urlsafe(32)
    record = await AuthService()._store_refresh_token(db, user.id, raw, None, None, get_settings())
    await db.flush()
    return browser_cookies(user, record.session_id)


def cookie_headers(jar: dict[str, str]) -> dict[str, str]:
    """Headers of a browser request carrying the cookies *jar* and a CSRF token, for any method.

    The CSRF token is signed the way ``CSRFMiddleware`` signs the one a page gets.
    """
    from specivo.core.middleware import CSRFMiddleware

    csrf = CSRFMiddleware(app=None)._generate_token()  # type: ignore[arg-type]
    full = {**jar, "csrf_token": csrf}
    return {"Cookie": "; ".join(f"{k}={v}" for k, v in full.items()), "x-csrf-token": csrf}


def browser_auth_headers(user: User) -> dict[str, str]:
    """Headers of a browser request of *user* (:func:`browser_cookies` and a CSRF token), for any method."""
    return cookie_headers(browser_cookies(user))
