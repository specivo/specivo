"""Administration and incident response for calendar feeds.

- The instance switch ``calendar_feeds_enabled`` changes only through
  ``/api/v1/admin/settings/calendar-feeds/`` and the settings page, audited
  (``calendar_feeds_switch_changed``); the generic settings PATCH refuses it.
- A person's feeds are revoked wherever their account is recovered or taken
  away: an administrator's password reset (REST and CLI), the emailed reset,
  an email address change (confirmed by the person or set by an
  administrator), "sign out everywhere", a forced password change, expiring
  legacy passwords, deactivation and an IdP deprovisioning. Each path counts
  them in its own audit entry (``calendar_feeds_revoked``). A voluntary
  password change keeps them.
- An administrator revokes all feeds of another person at once, from a
  signed-in session only (REST and the admin user page); an API key is
  refused, through REST and at the service (what an MCP tool would call).
  Audited with the count, never a token. Other people's feeds stay.
- An administrator signs a person out everywhere (REST and the admin user
  page): every session and feed of the person ends in one step, an old
  session token answers 401, and other people keep theirs. Same refusals as
  the feed revoke; audited with both counts.
- No feed outlives a sweep: the sweep locks the owner's row first, and a
  creation, under the same lock, checks again that its session is live and
  the account may hold credentials.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from specivo.core.browser_binding import BINDING_COOKIE
from specivo.core.exceptions import AppError
from specivo.core.utils import utcnow
from specivo.models.auth import PasswordResetToken
from specivo.models.calendar_feed import CalendarFeed
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.sso import SsoProvider
from specivo.models.user import User
from specivo.schemas.calendar_feed import CalendarFeedCreate
from specivo.services import acting_principal
from specivo.services.api_key_service import ApiKeyService
from specivo.services.auth_service import AuthService, _hash_token
from specivo.services.calendar_feed_revocation import admin_revoke_feeds, revoke_all_feeds
from specivo.services.calendar_feed_service import ENABLED_SETTING_KEY, CalendarFeedService, feeds_enabled
from specivo.services.email_change_service import EmailChangeService
from specivo.services.security_audit_service import AuditEvent
from specivo.services.settings_service import SettingsService
from specivo.services.user_service import UserService
from specivo.testing.browser_client import replayed_token_headers
from specivo.testing.conftest_base import only_own_audit_rows
from specivo.testing.oidc_mock import OMIT, MockIdP
from specivo.testing.sso import link_identity
from tests.factories.user import TEST_PASSWORD, AdminUserFactory, UserFactory
from tests.integration.feed_helpers import fetch, make_feed

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SWITCH_URL = "/api/v1/admin/settings/calendar-feeds/"
NEW_PASSWORD = "Another-Strong-Passw0rd!"
MAIL_DELAY = "specivo.tasks.notifications.send_notification_email.delay"
_CONFIRM_TOKEN = re.compile(r"/confirm-email/\?token=([A-Za-z0-9_\-]+)")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _person(db: AsyncSession, login: str, factory: Any = UserFactory, **fields: Any) -> User:
    user = factory.build(login=login, email=f"{login}@example.com", status="active", **fields)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _feeds(db: AsyncSession, owner: User, count: int = 2) -> list[str]:
    """*count* committed feeds of *owner*; their tokens."""
    return [(await make_feed(db, owner, name=f"Feed {n}"))[1] for n in range(count)]


async def _active(db: AsyncSession, owner: User) -> int:
    rows = await db.execute(
        select(CalendarFeed.id).where(CalendarFeed.user_id == owner.id, CalendarFeed.revoked_at.is_(None))
    )
    return len(rows.all())


async def _answers(client: AsyncClient, tokens: list[str]) -> list[int]:
    return [(await fetch(client, token)).status_code for token in tokens]


async def _sign_in(client: AsyncClient, login: str, password: str = TEST_PASSWORD) -> str:
    resp = await client.post("/api/v1/auth/login/", json={"login": login, "password": password})
    assert resp.status_code == 200, resp.text
    client.cookies.clear()
    return resp.json()["access_token"]


def _bearer(credential: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {credential}"}


async def _session_answer(client: AsyncClient, access: str) -> int:
    """The status an API request with *access* sent as the session cookie gets."""
    client.cookies.clear()
    return (await client.get("/api/v1/auth/sessions/", headers={"Cookie": f"access_token={access}"})).status_code


def _code(resp: Response) -> str:
    return resp.json()["errors"][0]["code"]


async def _rows(db: AsyncSession, event: AuditEvent) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(SecurityAuditLog.event_type == event).order_by(SecurityAuditLog.id)
    return list((await db.execute(only_own_audit_rows(stmt))).scalars().all())


async def _admin_key(db: AsyncSession, admin: User) -> str:
    _key, raw = await ApiKeyService().create_key(db, admin.id, "incident-bot")
    await db.commit()
    return raw


def _set_cookie_value(resp: Response, name: str) -> str:
    for key, value in resp.headers.multi_items():
        if key.lower() == "set-cookie" and value.startswith(f"{name}="):
            return value.split("=", 1)[1].split(";")[0].strip()
    return ""


class _Browser:
    """An administrator in a browser: session cookie and CSRF token, plain form posts."""

    def __init__(self, client: AsyncClient) -> None:
        self.client = client
        self.cookies: dict[str, str] = {}

    async def sign_in(self, login: str) -> None:
        resp = await self.client.post("/api/v1/auth/login/", json={"login": login, "password": TEST_PASSWORD})
        assert resp.status_code == 200, resp.text
        self.client.cookies.clear()
        # The session cookie and the browser binding the sign-in set: a browser session, not a replayed token.
        self.cookies["access_token"] = resp.json()["access_token"]
        self.cookies[BINDING_COOKIE] = _set_cookie_value(resp, BINDING_COOKIE)
        self.cookies["csrf_token"] = _set_cookie_value(await self.get("/login/"), "csrf_token")

    def _headers(self) -> dict[str, str]:
        return {"Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items())}

    async def get(self, url: str) -> Response:
        return await self.client.get(url, headers=self._headers())

    async def post(self, url: str, **fields: str) -> Response:
        data = {"csrf_token": self.cookies["csrf_token"], **fields}
        return await self.client.post(url, data=data, headers=self._headers())


async def _browser(client: AsyncClient, db: AsyncSession, login: str) -> tuple[_Browser, User]:
    admin = await _person(db, login, AdminUserFactory)
    browser = _Browser(client)
    await browser.sign_in(login)
    return browser, admin


# ---------------------------------------------------------------------------
# The instance switch
# ---------------------------------------------------------------------------


class TestSwitch:
    async def test_turning_feeds_off_and_on_is_audited_and_applies_at_once(
        self, admin_browser_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        owner = await _person(db_session, "cfa_switch_owner")
        tokens = await _feeds(db_session, owner, 1)
        assert (await admin_browser_client.get(SWITCH_URL)).json() == {"enabled": True}

        off = await admin_browser_client.patch(SWITCH_URL, json={"enabled": False})
        assert off.status_code == 200, off.text
        assert off.json() == {"enabled": False}
        assert await _answers(client, tokens) == [404]
        assert (await admin_browser_client.get(SWITCH_URL)).json() == {"enabled": False}

        on = await admin_browser_client.patch(SWITCH_URL, json={"enabled": True})
        assert on.json() == {"enabled": True}
        assert await _answers(client, tokens) == [200]

        rows = await _rows(db_session, AuditEvent.CALENDAR_FEEDS_SWITCH_CHANGED)
        admin = admin_browser_client.state.user  # type: ignore[attr-defined]
        assert [(r.user_id, r.details["old"], r.details["new"]) for r in rows] == [
            (admin.id, True, False),
            (admin.id, False, True),
        ]
        assert all(r.details["setting"] == ENABLED_SETTING_KEY for r in rows)
        assert all(r.details["active_feeds"] >= 1 for r in rows)

    async def test_a_request_that_changes_nothing_writes_nothing(
        self, admin_browser_client: AsyncClient, db_session: AsyncSession
    ) -> None:
        assert (await admin_browser_client.patch(SWITCH_URL, json={"enabled": True})).status_code == 200
        assert await _rows(db_session, AuditEvent.CALENDAR_FEEDS_SWITCH_CHANGED) == []

    async def test_the_generic_settings_patch_refuses_the_key(
        self, admin_browser_client: AsyncClient, db_session: AsyncSession
    ) -> None:
        resp = await admin_browser_client.patch("/api/v1/admin/settings/", json={ENABLED_SETTING_KEY: "false"})
        assert resp.status_code == 422
        error = resp.json()["errors"][0]
        assert error["code"] == "setting_managed_elsewhere"
        assert SWITCH_URL in error["message"]
        assert await feeds_enabled(db_session)

    async def test_a_person_who_is_not_an_administrator_is_refused(
        self, auth_client: AsyncClient, db_session: AsyncSession
    ) -> None:
        assert (await auth_client.get(SWITCH_URL)).status_code == 403
        assert (await auth_client.patch(SWITCH_URL, json={"enabled": False})).status_code == 403
        assert await feeds_enabled(db_session)

    async def test_an_admin_key_may_turn_feeds_off_but_not_on(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        admin = await _person(db_session, "cfa_switch_key_admin", AdminUserFactory)
        headers = _bearer(await _admin_key(db_session, admin))

        off = await client.patch(SWITCH_URL, json={"enabled": False}, headers=headers)
        assert off.status_code == 200, off.text
        on = await client.patch(SWITCH_URL, json={"enabled": True}, headers=headers)
        assert on.status_code == 403
        assert _code(on) == "api_key_not_allowed"
        assert not await feeds_enabled(db_session)

    async def test_a_login_token_may_turn_feeds_off_but_not_on(
        self, admin_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """A Bearer login token, or the token a script replays as the session cookie, is no browser session."""
        assert (await admin_client.patch(SWITCH_URL, json={"enabled": False})).status_code == 200
        replayed = await replayed_token_headers(client, admin_client.state.token)  # type: ignore[attr-defined]
        for headers in ({}, replayed):
            sender = client if headers else admin_client
            on = await sender.patch(SWITCH_URL, json={"enabled": True}, headers=headers)
            assert on.status_code == 403, on.text
            assert _code(on) == "api_key_not_allowed"
        assert not await feeds_enabled(db_session)

    async def test_the_settings_page_has_its_own_audited_card(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        browser, admin = await _browser(client, db_session, "cfa_switch_page_admin")
        page = await browser.get("/admin/settings/")
        assert page.status_code == 200
        assert 'data-testid="calendar-feeds-switch"' in page.text
        assert 'action="/admin/settings/calendar-feeds/"' in page.text
        assert 'data-testid="calendar-feeds-turn-off"' in page.text

        done = await browser.post("/admin/settings/calendar-feeds/", enabled="false")
        assert done.status_code == 303
        assert not await feeds_enabled(db_session)
        page = await browser.get("/admin/settings/")
        assert 'data-testid="calendar-feeds-turn-on"' in page.text
        [row] = await _rows(db_session, AuditEvent.CALENDAR_FEEDS_SWITCH_CHANGED)
        assert (row.user_id, row.details["new"]) == (admin.id, False)

    async def test_an_existing_false_row_is_read_and_changed_in_place(
        self, admin_browser_client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await SettingsService().set_many(db_session, {ENABLED_SETTING_KEY: "off"})
        await db_session.commit()
        assert (await admin_browser_client.get(SWITCH_URL)).json() == {"enabled": False}
        assert (await admin_browser_client.patch(SWITCH_URL, json={"enabled": True})).json() == {"enabled": True}
        assert await SettingsService().get(db_session, ENABLED_SETTING_KEY) == "true"


# ---------------------------------------------------------------------------
# Feeds end with the account's other credentials
# ---------------------------------------------------------------------------


class TestRevokedWithTheAccount:
    async def test_an_admin_password_reset_revokes_the_feeds(
        self, admin_browser_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        target = await _person(db_session, "cfa_reset_target")
        bystander = await _person(db_session, "cfa_reset_bystander")
        tokens = await _feeds(db_session, target)
        kept = await _feeds(db_session, bystander, 1)

        resp = await admin_browser_client.post(
            f"/api/v1/admin/users/{target.id}/reset-password/", json={"password": NEW_PASSWORD}
        )

        assert resp.status_code == 200, resp.text
        assert await _answers(client, tokens) == [404, 404]
        assert await _answers(client, kept) == [200]
        changes = await _rows(db_session, AuditEvent.MEMBER_CHANGE)
        rows = [r for r in changes if r.details["target_user_id"] == target.id]
        assert [(r.details["action"], r.details["calendar_feeds_revoked"]) for r in rows] == [("password_reset", 2)]

    async def test_sign_out_everywhere_revokes_the_feeds(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await _person(db_session, "cfa_logout_all")
        tokens = await _feeds(db_session, user)
        access = await _sign_in(client, user.login)

        resp = await client.post("/api/v1/auth/logout-all/", headers=_bearer(access))

        assert resp.status_code == 200, resp.text
        await db_session.refresh(user)
        assert user.mail_reply_epoch == 1
        assert await _answers(client, tokens) == [404, 404]
        rows = [r for r in await _rows(db_session, AuditEvent.SESSIONS_REVOKED) if r.details["reason"] == "logout_all"]
        assert [(r.user_id, r.details["calendar_feeds_revoked"]) for r in rows] == [(user.id, 2)]

    async def test_a_forced_password_change_revokes_the_feeds(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await _person(db_session, "cfa_forced", must_change_password=True)
        tokens = await _feeds(db_session, user)
        access = await _sign_in(client, user.login)

        resp = await client.post(
            "/api/v1/auth/change-password/",
            json={"current_password": TEST_PASSWORD, "new_password": NEW_PASSWORD},
            headers=_bearer(access),
        )

        assert resp.status_code == 200, resp.text
        await db_session.refresh(user)
        assert user.mail_reply_epoch == 1
        assert await _answers(client, tokens) == [404, 404]
        [row] = [r for r in await _rows(db_session, AuditEvent.PASSWORD_CHANGED) if r.user_id == user.id]
        assert row.details["calendar_feeds_revoked"] == 2

    async def test_a_voluntary_password_change_keeps_the_feeds(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await _person(db_session, "cfa_voluntary")
        tokens = await _feeds(db_session, user, 1)
        access = await _sign_in(client, user.login)

        resp = await client.post(
            "/api/v1/auth/change-password/",
            json={"current_password": TEST_PASSWORD, "new_password": NEW_PASSWORD},
            headers=_bearer(access),
        )

        assert resp.status_code == 200, resp.text
        await db_session.refresh(user)
        assert user.mail_reply_epoch == 0
        assert await _answers(client, tokens) == [200]
        [row] = [r for r in await _rows(db_session, AuditEvent.PASSWORD_CHANGED) if r.user_id == user.id]
        assert "calendar_feeds_revoked" not in row.details

    async def test_deactivation_revokes_the_feeds_and_reactivation_does_not_bring_them_back(
        self, admin_browser_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        target = await _person(db_session, "cfa_deact")
        tokens = await _feeds(db_session, target)

        resp = await admin_browser_client.post(f"/api/v1/admin/users/{target.id}/deactivate/")

        assert resp.status_code == 200, resp.text
        assert resp.json()["calendar_feeds_revoked"] == 2
        assert await _active(db_session, target) == 0
        rows = [r for r in await _rows(db_session, AuditEvent.USER_DEPROVISIONED) if r.details["user_id"] == target.id]
        assert [r.details["calendar_feeds_revoked"] for r in rows] == [2]
        assert (await admin_browser_client.post(f"/api/v1/admin/users/{target.id}/reactivate/")).status_code == 200
        assert await _answers(client, tokens) == [404, 404]

    async def test_a_reactivation_sweeps_feeds_left_from_before(
        self, admin_browser_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        target = await _person(db_session, "cfa_reactivate")
        tokens = await _feeds(db_session, target)
        # Deactivated the way accounts were before feeds were swept: the feeds are still active rows.
        target.status = "deactivated"
        await db_session.commit()

        resp = await admin_browser_client.post(f"/api/v1/admin/users/{target.id}/reactivate/")

        assert resp.status_code == 200, resp.text
        assert await _active(db_session, target) == 0
        assert await _answers(client, tokens) == [404, 404]

    async def test_the_cli_password_reset_revokes_the_feeds(self, db_session: AsyncSession) -> None:
        from specivo.cli.admin import _reset_password

        user = await _person(db_session, "cfa_cli_reset")
        await _feeds(db_session, user)
        await _reset_password(db_session, user.login, NEW_PASSWORD)
        assert await _active(db_session, user) == 0

    async def test_expiring_legacy_passwords_revokes_the_feeds(self, db_session: AsyncSession) -> None:
        import bcrypt

        from specivo.cli.admin import expire_legacy_passwords
        from specivo.services.password_hashers import ForeignBcryptHasher

        user = await _person(db_session, "cfa_legacy")
        await _feeds(db_session, user)
        foreign = "$2y$" + bcrypt.hashpw(b"x", bcrypt.gensalt(4)).decode()[4:]
        user.password_hash = ForeignBcryptHasher().from_source({"hash": foreign})  # an imported hash: legacy
        await db_session.flush()
        assert await expire_legacy_passwords(db_session) >= 1
        assert await _active(db_session, user) == 0

    async def test_an_idp_deprovisioning_revokes_the_feeds(
        self, client: AsyncClient, db_session: AsyncSession, sso_provider: SsoProvider, mock_idp: MockIdP
    ) -> None:
        sso_provider.backchannel_logout_enabled = True
        sso_provider.backchannel_action = "deprovision"
        user = UserFactory.build(login="cfa_sso_only", email="cfa_sso_only@example.com", password_hash=None)
        db_session.add(user)
        await db_session.flush()
        await link_identity(db_session, user, sso_provider, subject=mock_idp.default_sub)
        await db_session.commit()
        tokens = await _feeds(db_session, user)

        resp = await client.post(
            f"/auth/oidc/{sso_provider.slug}/backchannel-logout/",
            data={"logout_token": mock_idp.mint_logout_token(sid=OMIT)},
        )

        assert resp.status_code == 200, resp.text
        assert await _answers(client, tokens) == [404, 404]
        rows = [r for r in await _rows(db_session, AuditEvent.USER_DEPROVISIONED) if r.details["user_id"] == user.id]
        assert [r.details["calendar_feeds_revoked"] for r in rows] == [2]

    async def test_an_emailed_reset_revokes_the_feeds(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await _person(db_session, "cfa_email_reset")
        bystander = await _person(db_session, "cfa_email_reset_bystander")
        tokens = await _feeds(db_session, user)
        kept = await _feeds(db_session, bystander, 1)
        raw = "cfa-email-reset-token"
        db_session.add(
            PasswordResetToken(user_id=user.id, token_hash=_hash_token(raw), expires_at=utcnow() + timedelta(hours=1))
        )
        await db_session.commit()

        resp = await client.post("/api/v1/auth/reset-password/", json={"token": raw, "new_password": NEW_PASSWORD})

        assert resp.status_code == 200, resp.text
        assert await _answers(client, tokens) == [404, 404]
        assert await _answers(client, kept) == [200]
        [done] = [r for r in await _rows(db_session, AuditEvent.PASSWORD_RESET_COMPLETED) if r.user_id == user.id]
        assert done.details == {"calendar_feeds_revoked": 2, "email_changes_cancelled": 0}
        rows = [
            r for r in await _rows(db_session, AuditEvent.SESSIONS_REVOKED) if r.details["reason"] == "password_reset"
        ]
        assert [(r.user_id, r.details["calendar_feeds_revoked"]) for r in rows] == [(user.id, 2)]

    async def test_a_confirmed_email_change_revokes_the_feeds(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await _person(db_session, "cfa_email_change")
        bystander = await _person(db_session, "cfa_email_change_bystander")
        tokens = await _feeds(db_session, user)
        kept = await _feeds(db_session, bystander, 1)
        with patch(MAIL_DELAY) as delay:
            await EmailChangeService().request_change(
                db_session, user, new_email="cfa-email-new@example.com", current_password=TEST_PASSWORD, session_id=None
            )
        await db_session.commit()
        match = _CONFIRM_TOKEN.search(delay.call_args.args[3])
        assert match is not None

        with patch(MAIL_DELAY):
            resp = await client.post("/api/v1/auth/confirm-email/", json={"token": match.group(1)})

        assert resp.status_code == 200, resp.text
        assert await _answers(client, tokens) == [404, 404]
        assert await _answers(client, kept) == [200]
        [row] = [r for r in await _rows(db_session, AuditEvent.EMAIL_CHANGED) if r.user_id == user.id]
        assert (row.details["by"], row.details["calendar_feeds_revoked"]) == ("user", 2)

    async def test_an_admin_email_change_revokes_the_feeds(
        self, admin_browser_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        target = await _person(db_session, "cfa_admin_email")
        tokens = await _feeds(db_session, target)

        with patch(MAIL_DELAY):
            resp = await admin_browser_client.patch(
                f"/api/v1/admin/users/{target.id}/email/", json={"email": "cfa-admin-email-new@example.com"}
            )

        assert resp.status_code == 200, resp.text
        assert await _answers(client, tokens) == [404, 404]
        [row] = [
            r for r in await _rows(db_session, AuditEvent.EMAIL_CHANGED) if r.details["target_user_id"] == target.id
        ]
        assert (row.details["by"], row.details["calendar_feeds_revoked"]) == ("admin", 2)

    async def test_revoking_none_is_zero(self, db_session: AsyncSession) -> None:
        user = await _person(db_session, "cfa_none")
        assert await revoke_all_feeds(db_session, user.id) == 0


# ---------------------------------------------------------------------------
# An administrator revokes another person's feeds
# ---------------------------------------------------------------------------


def _revoke_url(user: User) -> str:
    return f"/api/v1/admin/users/{user.id}/calendar-feeds/revoke/"


class TestAdminRevoke:
    async def test_all_feeds_of_the_person_end_and_the_revoke_is_audited(
        self, admin_browser_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        target = await _person(db_session, "cfa_admin_target")
        bystander = await _person(db_session, "cfa_admin_bystander")
        tokens = await _feeds(db_session, target, 3)
        kept = await _feeds(db_session, bystander, 1)

        resp = await admin_browser_client.post(_revoke_url(target))

        assert resp.status_code == 200, resp.text
        assert resp.json() == {"revoked": 3}
        assert await _answers(client, tokens) == [404, 404, 404]
        assert await _answers(client, kept) == [200]
        [row] = [r for r in await _rows(db_session, AuditEvent.CALENDAR_FEEDS_REVOKED) if r.resource_id == target.id]
        admin = admin_browser_client.state.user  # type: ignore[attr-defined]
        assert row.user_id == admin.id and row.resource_type == "user"
        assert row.details == {
            "reason": "admin",
            "target_user_id": target.id,
            "target_login": target.login,
            "count": 3,
        }
        assert all(token not in repr(row.details) for token in tokens)

        again = await admin_browser_client.post(_revoke_url(target))
        assert again.json() == {"revoked": 0}

    async def test_a_person_who_is_not_an_administrator_is_refused(
        self, auth_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        target = await _person(db_session, "cfa_admin_nonadmin_target")
        tokens = await _feeds(db_session, target, 1)
        assert (await auth_client.post(_revoke_url(target))).status_code == 403
        assert await _answers(client, tokens) == [200]

    async def test_an_admin_api_key_is_refused(self, client: AsyncClient, db_session: AsyncSession) -> None:
        admin = await _person(db_session, "cfa_admin_key_admin", AdminUserFactory)
        target = await _person(db_session, "cfa_admin_key_target")
        tokens = await _feeds(db_session, target, 1)

        resp = await client.post(_revoke_url(target), headers=_bearer(await _admin_key(db_session, admin)))

        assert resp.status_code == 403
        assert _code(resp) == "api_key_not_allowed"
        assert await _answers(client, tokens) == [200]

    async def test_a_login_token_is_refused_as_bearer_and_replayed_as_the_cookie(
        self, admin_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        target = await _person(db_session, "cfa_admin_token_target")
        tokens = await _feeds(db_session, target, 1)

        bearer = await admin_client.post(_revoke_url(target))
        replayed = await client.post(
            _revoke_url(target),
            headers=await replayed_token_headers(client, admin_client.state.token),  # type: ignore[attr-defined]
        )

        for resp in (bearer, replayed):
            assert resp.status_code == 403, resp.text
            assert _code(resp) == "api_key_not_allowed"
        assert await _answers(client, tokens) == [200]

    async def test_the_service_refuses_a_call_through_a_key_as_an_mcp_tool_would_make(
        self, db_session: AsyncSession
    ) -> None:
        admin = await _person(db_session, "cfa_admin_mcp_admin", AdminUserFactory)
        target = await _person(db_session, "cfa_admin_mcp_target")
        await _feeds(db_session, target, 1)
        key, _raw = await ApiKeyService().create_key(db_session, admin.id, "mcp")

        with acting_principal.bound(acting_principal.resolve(admin, key)), pytest.raises(AppError) as refused:
            await admin_revoke_feeds(db_session, target, admin)

        assert (refused.value.status_code, refused.value.code) == (403, "api_key_not_allowed")
        assert await _active(db_session, target) == 1

    async def test_an_unknown_person_is_404(self, admin_browser_client: AsyncClient) -> None:
        url = "/api/v1/admin/users/2000000000/calendar-feeds/revoke/"
        assert (await admin_browser_client.post(url)).status_code == 404

    async def test_the_admin_user_page_refuses_a_replayed_login_token(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        """The form post with the token as the cookie and a CSRF token from a GET: no browser binding, 403."""
        await _person(db_session, "cfa_page_replay_admin", AdminUserFactory)
        target = await _person(db_session, "cfa_page_replay_target")
        tokens = await _feeds(db_session, target, 1)
        headers = await replayed_token_headers(client, await _sign_in(client, "cfa_page_replay_admin"))

        resp = await client.post(
            f"/admin/users/{target.id}/calendar-feeds/revoke/",
            data={"csrf_token": headers["x-csrf-token"]},
            headers={"Cookie": headers["Cookie"]},
        )

        assert resp.status_code == 403, resp.text
        assert await _answers(client, tokens) == [200]

    async def test_the_admin_user_page_revokes_after_a_confirmation(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        browser, _admin = await _browser(client, db_session, "cfa_page_admin")
        target = await _person(db_session, "cfa_page_target")
        tokens = await _feeds(db_session, target)

        page = await browser.get(f"/admin/users/{target.id}/")
        assert page.status_code == 200
        assert "2 active calendar feeds" in page.text
        assert f'action="/admin/users/{target.id}/calendar-feeds/revoke/"' in page.text
        assert 'data-testid="admin-user-revoke-feeds"' in page.text
        assert "Revoke all 2 calendar feeds of this person?" in page.text  # the data-confirm question

        done = await browser.post(f"/admin/users/{target.id}/calendar-feeds/revoke/")

        assert done.status_code == 303
        assert done.headers["location"].endswith("?account=feeds_revoked")
        assert await _answers(client, tokens) == [404, 404]
        page = await browser.get(done.headers["location"])
        assert "Calendar feeds revoked." in page.text
        assert "0 active calendar feeds" in page.text
        assert 'data-testid="admin-user-revoke-feeds"' not in page.text


# ---------------------------------------------------------------------------
# An administrator signs a person out everywhere
# ---------------------------------------------------------------------------


def _sign_out_url(user: User) -> str:
    return f"/api/v1/admin/users/{user.id}/sign-out-everywhere/"


class TestAdminSignOutEverywhere:
    async def test_every_session_and_feed_of_the_person_ends_and_it_is_audited(
        self, admin_browser_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        target = await _person(db_session, "cfa_out_target")
        bystander = await _person(db_session, "cfa_out_bystander")
        tokens = await _feeds(db_session, target)
        kept = await _feeds(db_session, bystander, 1)
        sessions = [await _sign_in(client, target.login) for _ in range(2)]
        other = await _sign_in(client, bystander.login)

        resp = await admin_browser_client.post(_sign_out_url(target))

        assert resp.status_code == 200, resp.text
        assert resp.json() == {"sessions_revoked": 2, "calendar_feeds_revoked": 2}
        assert [await _session_answer(client, access) for access in sessions] == [401, 401]
        assert await _answers(client, tokens) == [404, 404]
        assert await _session_answer(client, other) == 200
        assert await _answers(client, kept) == [200]
        admin = admin_browser_client.state.user  # type: ignore[attr-defined]
        [row] = [r for r in await _rows(db_session, AuditEvent.MEMBER_CHANGE) if r.resource_id == target.id]
        assert row.user_id == admin.id and row.resource_type == "user"
        assert row.details == {
            "action": "signed_out_everywhere",
            "target_user_id": target.id,
            "target_login": target.login,
            "sessions_revoked": 2,
            "calendar_feeds_revoked": 2,
            "email_changes_cancelled": 0,
            "password_resets_cancelled": 0,
        }
        assert all(token not in repr(row.details) for token in [*tokens, *sessions])
        ended = [r for r in await _rows(db_session, AuditEvent.SESSIONS_REVOKED) if target.id in r.details["user_ids"]]
        assert [(r.user_id, r.details["reason"], r.details["calendar_feeds_revoked"]) for r in ended] == [
            (admin.id, "signed_out_everywhere", 2)
        ]

    async def test_nothing_to_end_is_still_audited(
        self, admin_browser_client: AsyncClient, db_session: AsyncSession
    ) -> None:
        target = await _person(db_session, "cfa_out_empty")

        resp = await admin_browser_client.post(_sign_out_url(target))

        assert resp.json() == {"sessions_revoked": 0, "calendar_feeds_revoked": 0}
        await db_session.refresh(target)
        assert target.mail_reply_epoch == 1
        [row] = [r for r in await _rows(db_session, AuditEvent.MEMBER_CHANGE) if r.resource_id == target.id]
        assert row.details["action"] == "signed_out_everywhere"

    async def test_a_person_who_is_not_an_administrator_is_refused(
        self, auth_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        target = await _person(db_session, "cfa_out_nonadmin_target")
        tokens = await _feeds(db_session, target, 1)
        access = await _sign_in(client, target.login)

        assert (await auth_client.post(_sign_out_url(target))).status_code == 403
        assert await _session_answer(client, access) == 200
        assert await _answers(client, tokens) == [200]

    async def test_an_admin_api_key_is_refused(self, client: AsyncClient, db_session: AsyncSession) -> None:
        admin = await _person(db_session, "cfa_out_key_admin", AdminUserFactory)
        target = await _person(db_session, "cfa_out_key_target")
        tokens = await _feeds(db_session, target, 1)
        access = await _sign_in(client, target.login)

        resp = await client.post(_sign_out_url(target), headers=_bearer(await _admin_key(db_session, admin)))

        assert resp.status_code == 403
        assert _code(resp) == "api_key_not_allowed"
        assert await _session_answer(client, access) == 200
        assert await _answers(client, tokens) == [200]

    async def test_the_service_refuses_a_call_through_a_key_as_an_mcp_tool_would_make(
        self, db_session: AsyncSession
    ) -> None:
        admin = await _person(db_session, "cfa_out_mcp_admin", AdminUserFactory)
        target = await _person(db_session, "cfa_out_mcp_target")
        await _feeds(db_session, target, 1)
        key, _raw = await ApiKeyService().create_key(db_session, admin.id, "mcp")

        with acting_principal.bound(acting_principal.resolve(admin, key)), pytest.raises(AppError) as refused:
            await UserService().admin_sign_out_everywhere(db_session, target, admin)

        assert (refused.value.status_code, refused.value.code) == (403, "api_key_not_allowed")
        assert await _active(db_session, target) == 1

    async def test_the_service_refuses_a_person_who_is_not_an_administrator(self, db_session: AsyncSession) -> None:
        actor = await _person(db_session, "cfa_out_svc_actor")
        target = await _person(db_session, "cfa_out_svc_target")
        await _feeds(db_session, target, 1)

        with pytest.raises(AppError) as refused:
            await UserService().admin_sign_out_everywhere(db_session, target, actor)

        assert refused.value.status_code == 403
        assert await _active(db_session, target) == 1

    async def test_an_unknown_person_is_404(self, admin_browser_client: AsyncClient) -> None:
        assert (
            await admin_browser_client.post("/api/v1/admin/users/2000000000/sign-out-everywhere/")
        ).status_code == 404

    async def test_the_admin_user_page_signs_out_after_a_confirmation(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        browser, admin = await _browser(client, db_session, "cfa_out_page_admin")
        target = await _person(db_session, "cfa_out_page_target")
        tokens = await _feeds(db_session, target)
        access = await _sign_in(client, target.login)

        page = await browser.get(f"/admin/users/{target.id}/")
        assert page.status_code == 200
        assert f'action="/admin/users/{target.id}/sign-out-everywhere/"' in page.text
        assert 'data-testid="admin-user-sign-out-everywhere"' in page.text
        assert "Sign this person out everywhere?" in page.text  # the data-confirm question

        done = await browser.post(f"/admin/users/{target.id}/sign-out-everywhere/")

        assert done.status_code == 303
        assert done.headers["location"].endswith("?account=signed_out")
        assert await _session_answer(client, access) == 401
        assert await _answers(client, tokens) == [404, 404]
        page = await browser.get(done.headers["location"])
        assert "Signed out everywhere." in page.text
        assert "0 active calendar feeds" in page.text
        # The administrator's own page offers no button: their own sessions page does that.
        own = await browser.get(f"/admin/users/{admin.id}/")
        assert 'data-testid="admin-user-sign-out-everywhere"' not in own.text

    async def test_the_admin_user_page_refuses_a_person_who_is_not_an_administrator(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        await _person(db_session, "cfa_out_page_member")
        browser = _Browser(client)
        await browser.sign_in("cfa_out_page_member")
        target = await _person(db_session, "cfa_out_page_member_target")
        tokens = await _feeds(db_session, target, 1)

        resp = await browser.post(f"/admin/users/{target.id}/sign-out-everywhere/")

        assert resp.status_code == 403
        assert await _answers(client, tokens) == [200]


# ---------------------------------------------------------------------------
# No feed outlives a sweep: creation re-checks under the owner's lock
# ---------------------------------------------------------------------------


def _request_with(access: str) -> Request:
    headers = [(b"authorization", f"Bearer {access}".encode())]
    return Request({"type": "http", "method": "POST", "path": "/", "headers": headers})


class TestCreationAfterASweep:
    async def test_a_session_revoked_while_creating_cannot_create_a_feed(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await _person(db_session, "cfa_race_session")
        access = await _sign_in(client, user.login)
        # What a creation waiting for the owner's lock finds once "sign out everywhere" committed.
        await AuthService().logout_all(db_session, user.id)

        with pytest.raises(AppError) as refused:
            await CalendarFeedService().create(db_session, user, CalendarFeedCreate(name="Late"), _request_with(access))

        assert (refused.value.status_code, refused.value.code) == (401, "auth_token_revoked")
        assert await _active(db_session, user) == 0

    async def test_a_live_session_still_creates(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await _person(db_session, "cfa_race_live")
        access = await _sign_in(client, user.login)
        await CalendarFeedService().create(db_session, user, CalendarFeedCreate(name="Fine"), _request_with(access))
        assert await _active(db_session, user) == 1

    async def test_an_account_deactivated_while_creating_cannot_create_a_feed(self, db_session: AsyncSession) -> None:
        user = await _person(db_session, "cfa_race_deact")
        await db_session.execute(update(User).where(User.id == user.id).values(status="deactivated"))

        with pytest.raises(AppError) as refused:
            await CalendarFeedService().create(db_session, user, CalendarFeedCreate(name="Late"))

        assert refused.value.status_code == 401
        assert await _active(db_session, user) == 0

    async def test_the_sweep_locks_the_owner_row_first(self, db_session: AsyncSession) -> None:
        user = await _person(db_session, "cfa_race_lock")
        await _feeds(db_session, user, 1)
        locked: list[str] = []
        kinds: list[bool] = []

        def _record(state: Any) -> None:
            statement = state.statement
            lock = getattr(statement, "_for_update_arg", None)
            if lock is not None:
                locked.append(statement.get_final_froms()[0].name)
                kinds.append(bool(lock.key_share))

        event.listen(db_session.sync_session, "do_orm_execute", _record)
        try:
            assert await revoke_all_feeds(db_session, user.id) == 1
        finally:
            event.remove(db_session.sync_session, "do_orm_execute", _record)
        assert locked[:2] == ["users", "calendar_feeds"]
        # FOR NO KEY UPDATE on the user: a token refresh's insert (KEY SHARE) is not blocked, so no cycle.
        assert kinds[0] is True
