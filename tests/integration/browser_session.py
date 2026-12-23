"""Sign in over REST the ways a person can: a browser session, or a login token.

A login token is the person's identity but not a browser: acts reserved to a
person at the browser (redacting transcript text, confirming links as a
person, the session-only admin actions) treat it like an API key, sent as a
Bearer header or replayed as the session cookie. Tests of those acts compare
the channels.
"""

from __future__ import annotations

from httpx import AsyncClient

from specivo.core.browser_binding import BINDING_COOKIE
from specivo.testing.browser_client import replayed_token_headers, set_cookie_value
from specivo.testing.factories.user import TEST_PASSWORD


async def login_token(client: AsyncClient, login: str) -> str:
    """A login token for *login*; the session cookies the login set are dropped from the client."""
    resp = await client.post("/api/v1/auth/login/", json={"login": login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    client.cookies.clear()
    return str(resp.json()["access_token"])


async def token_headers(client: AsyncClient, login: str) -> dict[str, str]:
    """Headers of a request made with a login token (``Authorization: Bearer``)."""
    return {"Authorization": f"Bearer {await login_token(client, login)}"}


async def replayed_headers(client: AsyncClient, login: str) -> dict[str, str]:
    """Headers of a script replaying a login token as the session cookie, with a CSRF token from a GET."""
    return await replayed_token_headers(client, await login_token(client, login))


async def browser_headers(client: AsyncClient, login: str) -> dict[str, str]:
    """Headers of a browser request: the cookies the sign-in set (binding included) and the CSRF token."""
    resp = await client.post("/api/v1/auth/login/", json={"login": login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    client.cookies.clear()
    binding = set_cookie_value(resp, BINDING_COOKIE)
    assert binding, "the sign-in set no browser binding"
    cookie = f"access_token={resp.json()['access_token']}; {BINDING_COOKIE}={binding}"
    page = await client.get("/api/v1/auth/sessions/", headers={"Cookie": cookie})
    assert page.status_code == 200, page.text
    csrf = set_cookie_value(page, "csrf_token")
    assert csrf, "the GET set no CSRF cookie"
    client.cookies.clear()
    return {"Cookie": f"{cookie}; csrf_token={csrf}", "x-csrf-token": csrf}
