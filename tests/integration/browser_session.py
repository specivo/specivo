"""Sign in over REST the two ways a person can: a browser session, or a login token sent as a Bearer header.

A login token is the person's identity but not a browser: acts reserved to a
person at the browser (redacting transcript text, confirming links as a
person) treat it like an API key. Tests of those acts compare both channels.
"""

from __future__ import annotations

from httpx import AsyncClient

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


async def browser_headers(client: AsyncClient, login: str) -> dict[str, str]:
    """Headers of a browser request: the session cookie, and the CSRF token a page sends with a write."""
    cookie = f"access_token={await login_token(client, login)}"
    resp = await client.get("/api/v1/auth/sessions/", headers={"Cookie": cookie})
    assert resp.status_code == 200, resp.text
    csrf = next(
        value.split("=", 1)[1].split(";")[0].strip()
        for key, value in resp.headers.multi_items()
        if key.lower() == "set-cookie" and value.startswith("csrf_token=")
    )
    client.cookies.clear()
    return {"Cookie": f"{cookie}; csrf_token={csrf}", "x-csrf-token": csrf}
