"""The browser session guard: what counts as a person at the browser, and that a replayed token does not.

A browser session is the ``access_token`` cookie plus the ``browser_binding``
cookie its sign-in set (``specivo.core.browser_binding``). A login token sent
as ``Authorization: Bearer``, or replayed by a script as the cookie with a
CSRF token taken from any GET, is refused by every session-only action
(``specivo.services.browser_session``): here a session-only admin
route stands for them; the transcript, calendar switch and feed revoke tests
check their own.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.browser_binding import BINDING_COOKIE, binding_for, is_bound
from specivo.core.exceptions import AppError
from specivo.models.user import User
from specivo.services import acting_principal
from specivo.services.api_key_service import ApiKeyService
from specivo.services.browser_session import require_browser_session
from specivo.testing.browser_client import replayed_token_headers, set_cookie_value
from tests.factories.user import TEST_PASSWORD, AdminUserFactory, UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


async def _person(db: AsyncSession, login: str, *, admin: bool = False) -> User:
    factory = AdminUserFactory if admin else UserFactory
    user = factory.build(login=login, email=f"{login}@example.com", status="active")
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _login(client: AsyncClient, login: str) -> Response:
    resp = await client.post("/api/v1/auth/login/", json={"login": login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    client.cookies.clear()
    return resp


async def _with_csrf(client: AsyncClient, cookies: dict[str, str]) -> dict[str, str]:
    """Headers sending *cookies* and the CSRF token a GET with them hands out."""
    cookie = "; ".join(f"{k}={v}" for k, v in cookies.items())
    page = await client.get("/api/v1/auth/sessions/", headers={"Cookie": cookie})
    assert page.status_code == 200, page.text
    csrf = set_cookie_value(page, "csrf_token")
    assert csrf
    client.cookies.clear()
    return {"Cookie": f"{cookie}; csrf_token={csrf}", "x-csrf-token": csrf}


def _unlock_url(user: User) -> str:
    return f"/api/v1/admin/users/{user.id}/unlock/"


def _code(resp: Response) -> str:
    return str(resp.json()["errors"][0]["code"])


# ---------------------------------------------------------------------------
# The binding and the guard
# ---------------------------------------------------------------------------


class TestBinding:
    def test_the_binding_names_one_session(self) -> None:
        first, second = uuid.uuid4(), uuid.uuid4()
        assert binding_for(first) == binding_for(first)
        assert binding_for(first) != binding_for(second)
        assert is_bound(binding_for(first), first)
        assert not is_bound(binding_for(first), second)
        assert not is_bound(None, first) and not is_bound("", first)
        assert not is_bound(binding_for(first), None)
        # A crafted cookie (wrong length, non-ASCII) is refused, never an error.
        assert not is_bound("\u00e9" * 64, first) and not is_bound(binding_for(first)[:-1], first)
        # A session id alone does not give the binding: it is keyed with the server secret.
        assert binding_for(first) not in (first.hex, str(first))


class TestGuard:
    def test_a_browser_session_passes(self) -> None:
        with acting_principal.signed_in(7, by_token=False):
            require_browser_session(7)

    def test_a_login_token_is_refused(self) -> None:
        with acting_principal.signed_in(7, by_token=True), pytest.raises(AppError) as refused:
            require_browser_session(7, "needs the browser")
        assert (refused.value.status_code, refused.value.code) == (403, "api_key_not_allowed")
        assert refused.value.message == "needs the browser"

    async def test_an_api_key_is_refused(self, db_session: AsyncSession) -> None:
        admin = await _person(db_session, "bsg_guard_key_admin", admin=True)
        key, _raw = await ApiKeyService().create_key(db_session, admin.id, "bot")
        with acting_principal.bound(acting_principal.resolve(admin, key)), pytest.raises(AppError) as refused:
            require_browser_session(admin.id)
        assert refused.value.code == "api_key_not_allowed"

    def test_in_a_request_nobody_signed_in_is_refused(self) -> None:
        """Route dependencies fail closed: only a browser session passes."""
        with pytest.raises(AppError):
            require_browser_session(7)

    def test_a_service_called_outside_a_request_is_not_judged(self) -> None:
        require_browser_session(7, in_request=False)
        with acting_principal.signed_in(7, by_token=True), pytest.raises(AppError):
            require_browser_session(7, in_request=False)


# ---------------------------------------------------------------------------
# Sign-in, refresh and sign-out
# ---------------------------------------------------------------------------


class TestCookies:
    async def test_the_sign_in_sets_the_binding_as_an_httponly_cookie_never_in_the_body(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _person(db_session, "bsg_login_person")
        resp = await _login(client, "bsg_login_person")
        [header] = [v for k, v in resp.headers.multi_items() if k == "set-cookie" and v.startswith(BINDING_COOKIE)]
        assert "HttpOnly" in header and "SameSite=lax" in header.replace("Lax", "lax")
        binding = set_cookie_value(resp, BINDING_COOKIE)
        assert binding and binding not in resp.text

    async def test_a_refresh_token_sent_in_the_body_gets_no_binding(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _person(db_session, "bsg_refresh_body")
        refresh = (await _login(client, "bsg_refresh_body")).json()["refresh_token"]
        resp = await client.post("/api/v1/auth/refresh/", json={"refresh_token": refresh})
        assert resp.status_code == 200, resp.text
        assert set_cookie_value(resp, BINDING_COOKIE) is None

    async def test_a_browser_refresh_renews_its_binding(self, client: AsyncClient, db_session: AsyncSession) -> None:
        await _person(db_session, "bsg_refresh_cookie")
        login = await _login(client, "bsg_refresh_cookie")
        binding = set_cookie_value(login, BINDING_COOKIE)
        refresh = set_cookie_value(login, "refresh_token")
        resp = await client.post(
            "/api/v1/auth/refresh/", headers={"Cookie": f"refresh_token={refresh}; {BINDING_COOKIE}={binding}"}
        )
        assert resp.status_code == 200, resp.text
        assert set_cookie_value(resp, BINDING_COOKIE) == binding

    async def test_a_binding_of_another_session_is_not_renewed(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _person(db_session, "bsg_refresh_other")
        other = set_cookie_value(await _login(client, "bsg_refresh_other"), BINDING_COOKIE)
        refresh = set_cookie_value(await _login(client, "bsg_refresh_other"), "refresh_token")
        resp = await client.post(
            "/api/v1/auth/refresh/", headers={"Cookie": f"refresh_token={refresh}; {BINDING_COOKIE}={other}"}
        )
        assert resp.status_code == 200, resp.text
        assert set_cookie_value(resp, BINDING_COOKIE) is None

    async def test_sign_out_clears_the_binding(self, client: AsyncClient, db_session: AsyncSession) -> None:
        await _person(db_session, "bsg_logout")
        login = await _login(client, "bsg_logout")
        headers = await _with_csrf(
            client,
            {
                "access_token": login.json()["access_token"],
                BINDING_COOKIE: str(set_cookie_value(login, BINDING_COOKIE)),
            },
        )
        resp = await client.post("/api/v1/auth/logout/", headers=headers)
        assert resp.status_code in (200, 204), resp.text
        [cleared] = [v for k, v in resp.headers.multi_items() if k == "set-cookie" and v.startswith(BINDING_COOKIE)]
        assert "Max-Age=0" in cleared


# ---------------------------------------------------------------------------
# A session-only admin route
# ---------------------------------------------------------------------------


class TestSessionOnlyRoute:
    async def test_a_browser_session_passes(self, admin_browser_client: AsyncClient, db_session: AsyncSession) -> None:
        target = await _person(db_session, "bsg_route_browser_target")
        resp = await admin_browser_client.post(_unlock_url(target))
        assert resp.status_code == 200, resp.text

    async def test_a_bearer_login_token_is_refused(self, admin_client: AsyncClient, db_session: AsyncSession) -> None:
        target = await _person(db_session, "bsg_route_bearer_target")
        resp = await admin_client.post(_unlock_url(target))
        assert resp.status_code == 403 and _code(resp) == "api_key_not_allowed"

    async def test_a_token_replayed_as_the_cookie_is_refused(
        self, admin_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        target = await _person(db_session, "bsg_route_replay_target")
        headers = await replayed_token_headers(client, admin_client.state.token)  # type: ignore[attr-defined]
        resp = await client.post(_unlock_url(target), headers=headers)
        assert resp.status_code == 403 and _code(resp) == "api_key_not_allowed"

    async def test_a_binding_of_another_session_is_refused(self, client: AsyncClient, db_session: AsyncSession) -> None:
        admin = await _person(db_session, "bsg_route_swap_admin", admin=True)
        target = await _person(db_session, "bsg_route_swap_target")
        other = set_cookie_value(await _login(client, admin.login), BINDING_COOKIE)
        token = (await _login(client, admin.login)).json()["access_token"]
        headers = await _with_csrf(client, {"access_token": token, BINDING_COOKIE: str(other)})
        resp = await client.post(_unlock_url(target), headers=headers)
        assert resp.status_code == 403 and _code(resp) == "api_key_not_allowed"

    async def test_a_silent_refresh_keeps_a_browser_a_browser(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """The access cookie is gone; the refresh cookie renews it, and the binding still counts."""
        admin = await _person(db_session, "bsg_route_silent_admin", admin=True)
        target = await _person(db_session, "bsg_route_silent_target")
        login = await _login(client, admin.login)
        binding = str(set_cookie_value(login, BINDING_COOKIE))
        headers = await _with_csrf(client, {"access_token": login.json()["access_token"], BINDING_COOKIE: binding})
        csrf = headers["x-csrf-token"]
        refresh = set_cookie_value(login, "refresh_token")
        cookie = f"refresh_token={refresh}; {BINDING_COOKIE}={binding}; csrf_token={csrf}"

        resp = await client.post(_unlock_url(target), headers={"Cookie": cookie, "x-csrf-token": csrf})

        assert resp.status_code == 200, resp.text
        assert set_cookie_value(resp, BINDING_COOKIE) == binding

    async def test_a_silent_refresh_without_the_binding_is_refused(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        admin = await _person(db_session, "bsg_route_silent_nobind_admin", admin=True)
        target = await _person(db_session, "bsg_route_silent_nobind_target")
        login = await _login(client, admin.login)
        headers = await _with_csrf(client, {"access_token": login.json()["access_token"]})
        csrf = headers["x-csrf-token"]
        cookie = f"refresh_token={set_cookie_value(login, 'refresh_token')}; csrf_token={csrf}"

        resp = await client.post(_unlock_url(target), headers={"Cookie": cookie, "x-csrf-token": csrf})

        assert resp.status_code == 403 and _code(resp) == "api_key_not_allowed"
        assert set_cookie_value(resp, BINDING_COOKIE) is None
