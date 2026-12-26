"""Admin API keys cannot mint credentials or sessions, nor reach the SSO configuration.

A leaked administrator API key keeps working for ordinary administration
(reading users, locking or deactivating an account, project and workflow
settings), but every route that hands out a way to sign in needs an
administrator signed in with a session. Otherwise the key could reset another
administrator's password, sign in with it and then change single sign-on, so a
session-only gate on the SSO routes alone would be bypassable.

Gated routes answer 403 ``api_key_not_allowed`` and change nothing.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.user import User
from specivo.services.api_key_service import ApiKeyService
from specivo.testing.factories.user import TEST_PASSWORD, AdminUserFactory, UserFactory

pytestmark = pytest.mark.integration

NEW_PASSWORD = "brand-new-password-0001"


async def _user(db: AsyncSession, factory=UserFactory, **fields: Any) -> User:
    user = factory.build(**fields)
    db.add(user)
    await db.flush()
    return user


async def _key_headers(db: AsyncSession, user: User) -> dict[str, str]:
    _, raw = await ApiKeyService().create_key(db, user_id=user.id, name="admin-automation")
    await db.flush()
    return {"Authorization": f"Bearer {raw}"}


@pytest.fixture
async def key_client(admin_client: AsyncClient, db_session: AsyncSession) -> AsyncClient:
    """A client that authenticates as the fixture admin with an API key only (no cookies, no JWT)."""
    headers = await _key_headers(db_session, admin_client.state.user)  # type: ignore[attr-defined]
    transport = admin_client._transport
    assert isinstance(transport, ASGITransport)
    async with AsyncClient(transport=transport, base_url="http://test", headers=headers) as client:
        yield client


def _assert_refused(resp) -> None:
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == "api_key_not_allowed"


# ---------------------------------------------------------------------------
# The escalation chain
# ---------------------------------------------------------------------------


async def test_key_cannot_reset_an_admin_password_and_take_over_sso(
    key_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
) -> None:
    other_admin = await _user(db_session, AdminUserFactory, status="active")

    # Step 1 fails: the key cannot set a password it knows.
    _assert_refused(
        await key_client.post(f"/api/v1/admin/users/{other_admin.id}/reset-password/", json={"password": NEW_PASSWORD})
    )
    # So step 2 (sign in with it) fails, and step 3 is never reachable with a session.
    login = await client.post("/api/v1/auth/login/", json={"login": other_admin.login, "password": NEW_PASSWORD})
    assert login.status_code == 401
    # And the key cannot do step 3 itself either.
    _assert_refused(
        await key_client.post(
            "/api/v1/admin/sso/providers/",
            json={
                "slug": "gate-rogue",
                "display_name": "Rogue IdP",
                "issuer": "https://rogue.example.com",
                "client_id": "specivo",
                "client_secret": "rogue-secret-value-0001",
            },
        )
    )


# ---------------------------------------------------------------------------
# Every gated route
# ---------------------------------------------------------------------------


async def test_reset_password_is_session_only(key_client: AsyncClient, db_session: AsyncSession) -> None:
    target = await _user(db_session)
    before = target.password_hash
    _assert_refused(
        await key_client.post(f"/api/v1/admin/users/{target.id}/reset-password/", json={"password": NEW_PASSWORD})
    )
    await db_session.refresh(target)
    assert target.password_hash == before


async def test_create_user_with_a_password_is_session_only(key_client: AsyncClient) -> None:
    body = {"login": "gatepw", "email": "gate-pw@example.com", "display_name": "Gate", "password": NEW_PASSWORD}
    _assert_refused(await key_client.post("/api/v1/admin/users/", json=body))


async def test_key_cannot_create_a_person_and_take_it_over_by_forgot_password(
    key_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
) -> None:
    """No password, but an email the key holder controls: forgot-password would hand out a session."""
    from unittest.mock import patch

    from sqlalchemy import func, select

    body = {"login": "gatenopw", "email": "gate-nopw@example.com", "display_name": "Gate"}
    _assert_refused(await key_client.post("/api/v1/admin/users/", json=body))
    assert await db_session.scalar(select(func.count()).select_from(User).where(User.login == "gatenopw")) == 0

    with patch("specivo.tasks.notifications.send_notification_email.delay") as mock_delay:
        resp = await client.post("/api/v1/auth/forgot-password/", json={"email": "gate-nopw@example.com"})
    assert resp.status_code == 202
    mock_delay.assert_not_called()


@pytest.mark.parametrize(
    "extra",
    [
        {"status": "pending_verification"},
        {"is_admin": True},
        {"is_admin": True, "is_service_account": True},
    ],
    ids=["pending_person", "admin_person", "admin_service_account"],
)
async def test_create_person_or_admin_is_session_only(key_client: AsyncClient, extra: dict[str, Any]) -> None:
    body = {"login": "gateperson", "email": "gate-person@example.com", "display_name": "Gate", **extra}
    _assert_refused(await key_client.post("/api/v1/admin/users/", json=body))


async def test_create_service_account_stays_key_accessible(key_client: AsyncClient) -> None:
    """Automation provisions agent accounts with a key: no password, refused by password sign-in."""
    body = {"login": "gatebot", "email": "gate-bot@example.com", "display_name": "Gate bot", "is_service_account": True}
    resp = await key_client.post("/api/v1/admin/users/", json=body)
    assert resp.status_code == 201, resp.text
    assert resp.json()["is_service_account"] is True


async def test_create_person_works_with_a_session(admin_browser_client: AsyncClient) -> None:
    body = {"login": "gatesession", "email": "gate-session@example.com", "display_name": "Gate"}
    resp = await admin_browser_client.post("/api/v1/admin/users/", json=body)
    assert resp.status_code == 201, resp.text


async def test_unlock_is_session_only(key_client: AsyncClient, db_session: AsyncSession) -> None:
    target = await _user(db_session, status="locked", locked_until=None)
    _assert_refused(await key_client.post(f"/api/v1/admin/users/{target.id}/unlock/"))
    await db_session.refresh(target)
    assert target.status == "locked"


async def test_reactivate_is_session_only(key_client: AsyncClient, db_session: AsyncSession) -> None:
    target = await _user(db_session, status="deactivated")
    _assert_refused(await key_client.post(f"/api/v1/admin/users/{target.id}/reactivate/"))
    await db_session.refresh(target)
    assert target.status == "deactivated"


async def test_api_key_for_a_user_is_session_only(key_client: AsyncClient, db_session: AsyncSession) -> None:
    target = await _user(db_session)
    _assert_refused(await key_client.post(f"/api/v1/admin/users/{target.id}/api-keys/", json={"name": "minted"}))
    keys = await ApiKeyService().list_keys(session=db_session, user_id=target.id)
    assert keys == []


async def test_hermes_receiver_for_a_user_is_session_only(key_client: AsyncClient, db_session: AsyncSession) -> None:
    """A receiver records events as its account: minting one, or a new secret, needs a session."""
    from specivo.services.hermes_receiver_service import HermesReceiverService

    target = await _user(db_session)
    url = f"/api/v1/admin/users/{target.id}/hermes-receivers/"
    _assert_refused(await key_client.post(url, json={"name": "minted"}))
    assert await HermesReceiverService().list_for_user(db_session, target.id) == []

    minted = await HermesReceiverService().create(db_session, owner=target, name="existing", actor=target)
    receiver = minted.receiver
    await db_session.flush()
    _assert_refused(await key_client.patch(f"{url}{receiver.id}/", json={"rotate_secret": True}))
    # Switching it off and deleting it take access away, so a key may.
    resp = await key_client.patch(f"{url}{receiver.id}/", json={"is_active": False})
    assert resp.status_code == 200, resp.text
    assert "secret" not in resp.json() or resp.json()["secret"] is None
    _assert_refused(await key_client.patch(f"{url}{receiver.id}/", json={"is_active": True}))
    assert (await key_client.delete(f"{url}{receiver.id}/")).status_code == 204


async def test_email_change_is_session_only(key_client: AsyncClient, db_session: AsyncSession) -> None:
    """The address receives password reset links: setting it is a way to sign in."""
    target = await _user(db_session, email="gate-before@example.com")
    _assert_refused(
        await key_client.patch(f"/api/v1/admin/users/{target.id}/email/", json={"email": "gate-after@example.com"})
    )
    await db_session.refresh(target)
    assert target.email == "gate-before@example.com"


#: Every admin route that needs a session, as (module, method, path). The kill
#: switch and credential broker routers are not mounted, so they are checked
#: here by their dependencies rather than over HTTP.
SESSION_ONLY_ROUTES: list[tuple[str, str, str]] = [
    ("specivo.api.v1.admin.users", "POST", "/admin/users/{user_id}/reset-password/"),
    ("specivo.api.v1.admin.users", "PATCH", "/admin/users/{user_id}/email/"),
    ("specivo.api.v1.admin.users", "POST", "/admin/users/{user_id}/unlock/"),
    ("specivo.api.v1.admin.users", "POST", "/admin/users/{user_id}/reactivate/"),
    ("specivo.api.v1.admin.users", "POST", "/admin/users/{user_id}/api-keys/"),
    ("specivo.api.v1.admin.users", "POST", "/admin/users/{user_id}/hermes-receivers/"),
    # A mail source is a way in for mail that becomes comments: minting or re-keying one needs a session.
    ("specivo.api.v1.admin.mail_sources", "POST", "/admin/mail-sources/"),
    ("specivo.api.v1.admin.mail_sources", "POST", "/admin/mail-sources/{source_id}/rotate-secret/"),
    ("specivo.api.v1.admin.mail_sources", "POST", "/admin/mail-sources/imap/"),
    ("specivo.api.v1.admin.mail_sources", "PATCH", "/admin/mail-sources/{source_id}/imap/"),
    # Who an agent works for decides what an administrator agent may do.
    ("specivo.api.v1.admin.users", "PUT", "/admin/users/{user_id}/works-for/"),
    # Ending another person's sessions and feeds is incident response by a person, not a key.
    ("specivo.api.v1.admin.users", "POST", "/admin/users/{user_id}/calendar-feeds/revoke/"),
    ("specivo.api.v1.admin.users", "POST", "/admin/users/{user_id}/sign-out-everywhere/"),
    ("specivo.api.v1.admin.credentials", "POST", "/admin/credentials/issue/"),
    ("specivo.api.v1.admin.credentials", "POST", "/admin/external-systems/{system_id}/reactivate/"),
    ("specivo.api.v1.admin.sso", "POST", "/admin/sso/providers/"),
    ("specivo.api.v1.admin.sso", "PATCH", "/admin/sso/providers/{provider_id}/"),
    ("specivo.api.v1.admin.sso", "DELETE", "/admin/sso/providers/{provider_id}/"),
    ("specivo.api.v1.admin.sso", "PUT", "/admin/sso/providers/{provider_id}/group-mappings/"),
    ("specivo.api.v1.admin.sso", "POST", "/admin/sso/providers/{provider_id}/group-mappings/"),
    ("specivo.api.v1.admin.sso", "DELETE", "/admin/sso/providers/{provider_id}/group-mappings/{mapping_id}/"),
    ("specivo.api.v1.admin.sso", "PATCH", "/admin/settings/authentication/"),
    ("specivo.api.v1.admin.sso", "PATCH", "/admin/sso/providers/{provider_id}/scim/"),
    ("specivo.api.v1.admin.sso", "POST", "/admin/sso/providers/{provider_id}/scim/token/"),
    # Where a project's content (private issues included) is sent, and with which key.
    ("specivo.api.v1.concepts", "PUT", "/projects/{key}/ai-provider/"),
]


def _dependency_calls(dependant: Any) -> set[Any]:
    calls = {dependant.call}
    for sub in dependant.dependencies:
        calls |= _dependency_calls(sub)
    return calls


@pytest.mark.parametrize(("module", "method", "path"), SESSION_ONLY_ROUTES)
def test_session_only_routes_depend_on_the_gate(module: str, method: str, path: str) -> None:
    import importlib

    from fastapi.routing import APIRoute

    from specivo.api.v1.admin import require_admin_session_api

    router = importlib.import_module(module).router
    [route] = [r for r in router.routes if isinstance(r, APIRoute) and r.path == path and method in r.methods]
    assert require_admin_session_api in _dependency_calls(route.dependant)


def test_gate_lets_only_a_browser_session_through() -> None:
    """The admin session gate passes a browser session; a login token and an anonymous call are refused."""
    from types import SimpleNamespace

    from specivo.api.v1.admin import require_admin_session_api
    from specivo.core.exceptions import AppError
    from specivo.services import acting_principal

    admin = SimpleNamespace(id=41, is_admin=True)
    with acting_principal.signed_in(admin.id, by_token=False):
        assert require_admin_session_api(admin) is admin  # type: ignore[arg-type]
    with acting_principal.signed_in(admin.id, by_token=True), pytest.raises(AppError) as by_token:
        require_admin_session_api(admin)  # type: ignore[arg-type]
    with pytest.raises(AppError) as nobody:
        require_admin_session_api(admin)  # type: ignore[arg-type]
    for exc in (by_token, nobody):
        assert (exc.value.status_code, exc.value.code) == (403, "api_key_not_allowed")


async def test_web_reactivate_form_refuses_a_key(key_client: AsyncClient, db_session: AsyncSession) -> None:
    """The web form is no side door: web pages do not accept a key, so it is asked to sign in."""
    target = await _user(db_session, status="deactivated")
    resp = await key_client.post(f"/admin/users/{target.id}/reactivate/", follow_redirects=False)
    assert resp.status_code == 307, resp.text
    assert "/login/" in resp.headers["location"]
    await db_session.refresh(target)
    assert target.status == "deactivated"


# ---------------------------------------------------------------------------
# Still key-accessible: ordinary administration and incident response
# ---------------------------------------------------------------------------


async def test_ordinary_admin_routes_still_work_with_a_key(key_client: AsyncClient, db_session: AsyncSession) -> None:
    target = await _user(db_session)
    assert (await key_client.get("/api/v1/admin/users/")).status_code == 200
    assert (await key_client.get(f"/api/v1/admin/users/{target.id}/api-keys/")).status_code == 200
    assert (await key_client.get("/api/v1/admin/sso/providers/")).status_code == 200
    # Taking access away stays automatable.
    resp = await key_client.post(f"/api/v1/admin/users/{target.id}/lock/", json={})
    assert resp.status_code == 200, resp.text
    resp = await key_client.post(f"/api/v1/admin/users/{target.id}/deactivate/")
    assert resp.status_code == 200, resp.text


async def test_the_same_routes_work_with_a_session(admin_browser_client: AsyncClient, db_session: AsyncSession) -> None:
    target = await _user(db_session)
    resp = await admin_browser_client.post(
        f"/api/v1/admin/users/{target.id}/reset-password/", json={"password": NEW_PASSWORD}
    )
    assert resp.status_code == 200, resp.text
    resp = await admin_browser_client.post(f"/api/v1/admin/users/{target.id}/api-keys/", json={"name": "minted"})
    assert resp.status_code == 201, resp.text
    resp = await admin_browser_client.post(
        f"/api/v1/admin/users/{target.id}/hermes-receivers/", json={"name": "minted"}
    )
    assert resp.status_code == 201, resp.text
    assert TEST_PASSWORD  # the fixture admin signed in with it


# ---------------------------------------------------------------------------
# Opening access to everyone needs a session; taking it away does not
# ---------------------------------------------------------------------------


async def _project(db: AsyncSession, key: str, *, is_public: bool, anonymous: list[str] | None = None):
    from tests.factories.project import ProjectFactory

    project = ProjectFactory.build(key=key, identifier=key.lower(), is_public=is_public)
    project.anonymous_permissions = anonymous or []
    db.add(project)
    await db.commit()
    return project


async def test_a_key_cannot_make_a_project_public(
    key_client: AsyncClient, admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    project = await _project(db_session, "AKGPUB", is_public=False)
    resp = await key_client.patch(f"/api/v1/projects/{project.key}/", json={"is_public": True})
    _assert_refused(resp)
    await db_session.refresh(project)
    assert project.is_public is False
    # Renaming, or keeping it private, still works with a key.
    resp = await key_client.patch(f"/api/v1/projects/{project.key}/", json={"is_public": False, "name": "Renamed"})
    assert resp.status_code == 200, resp.text
    resp = await admin_client.patch(f"/api/v1/projects/{project.key}/", json={"is_public": True})
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_public"] is True
    # Making it private again takes access away: a key may.
    resp = await key_client.patch(f"/api/v1/projects/{project.key}/", json={"is_public": False})
    assert resp.status_code == 200, resp.text


async def test_a_key_cannot_add_anonymous_permissions(
    key_client: AsyncClient, admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    project = await _project(db_session, "AKGANON", is_public=True, anonymous=["view_issues"])
    url = f"/api/v1/admin/projects/{project.key}/anonymous-permissions/"
    resp = await key_client.patch(url, json={"anonymous_permissions": ["view_issues", "view_wiki"]})
    _assert_refused(resp)
    await db_session.refresh(project)
    assert project.anonymous_permissions == ["view_issues"]
    # Removing one works with a key, adding it back with a session.
    resp = await key_client.patch(url, json={"anonymous_permissions": []})
    assert resp.status_code == 200, resp.text
    resp = await admin_client.patch(url, json={"anonymous_permissions": ["view_wiki"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["anonymous_permissions"] == ["view_wiki"]


async def test_a_key_cannot_turn_anonymous_access_on(
    key_client: AsyncClient, admin_client: AsyncClient, db_session: AsyncSession
) -> None:
    from specivo.services.anonymous_access_service import is_anonymous_access_enabled

    url = "/api/v1/admin/settings/anonymous-access/"
    assert not await is_anonymous_access_enabled(db_session)
    resp = await key_client.patch(url, json={"enabled": True, "confirmed_projects": []})
    _assert_refused(resp)
    assert not await is_anonymous_access_enabled(db_session)

    resp = await admin_client.patch(url, json={"enabled": True})
    assert resp.status_code == 409, resp.text
    confirmed = [p["key"] for p in resp.json()["errors"][0]["details"]["projects"]]
    resp = await admin_client.patch(url, json={"enabled": True, "confirmed_projects": confirmed})
    assert resp.status_code == 200, resp.text
    # Turning it off takes access away: a key may.
    resp = await key_client.patch(url, json={"enabled": False})
    assert resp.status_code == 200, resp.text
    assert not await is_anonymous_access_enabled(db_session)
