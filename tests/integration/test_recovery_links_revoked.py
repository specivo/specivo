"""Compromise recovery ends the links an account can be taken over with.

- A pending email-change link stops working after the emailed password reset,
  an administrator's reset and an administrator's "sign out everywhere"; a
  link asked for before the current password was set is refused at
  confirmation as well (defence in depth).
- An unused password-reset link stops working after "sign out everywhere".
- A voluntary password change ends both kinds of link, and a pending change
  older than the current password gets no new link.
- An administrator's direct email change ends the person's sessions; an
  administrator changing their own address keeps the session they used.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.auth import PasswordResetToken
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.auth_service import _hash_token
from specivo.services.email_change_service import EmailChangeService
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.user import TEST_PASSWORD, AdminUserFactory, UserFactory
from tests.integration.browser_session import browser_headers

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

NEW_PASSWORD = "Another-Strong-Passw0rd!"
MAIL_DELAY = "specivo.tasks.notifications.send_notification_email.delay"
CONFIRM = "/api/v1/auth/confirm-email/"
_CONFIRM_TOKEN = re.compile(r"/confirm-email/\?token=([A-Za-z0-9_\-]+)")


async def _person(db: AsyncSession, login: str, factory: Any = UserFactory) -> User:
    user = factory.build(login=login, email=f"{login}@example.com", status="active")
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _sign_in(client: AsyncClient, login: str) -> str:
    resp = await client.post("/api/v1/auth/login/", json={"login": login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    client.cookies.clear()
    return resp.json()["access_token"]


async def _sign_in_browser(client: AsyncClient, login: str) -> tuple[str, dict[str, str]]:
    """*login* signed in in a browser: the access token and the headers of its requests (the admin actions)."""
    headers = await browser_headers(client, login)
    return headers["Cookie"].split("access_token=", 1)[1].split(";", 1)[0], headers


async def _answer(client: AsyncClient, access: str) -> int:
    client.cookies.clear()
    return (await client.get("/api/v1/auth/sessions/", headers={"Authorization": f"Bearer {access}"})).status_code


def _code(resp: Response) -> str:
    return resp.json()["errors"][0]["code"]


async def _pending_link(db: AsyncSession, user: User, new_email: str) -> str:
    """Start an email change for *user*; the raw token of its confirmation link."""
    with patch(MAIL_DELAY) as delay:
        await EmailChangeService().request_change(
            db, user, new_email=new_email, current_password=TEST_PASSWORD, session_id=None
        )
    await db.commit()
    match = _CONFIRM_TOKEN.search(delay.call_args.args[3])
    assert match is not None
    return match.group(1)


async def _confirm(client: AsyncClient, token: str) -> Response:
    with patch(MAIL_DELAY):
        return await client.post(CONFIRM, json={"token": token})


async def _reset_link(db: AsyncSession, user: User, raw: str) -> None:
    db.add(PasswordResetToken(user_id=user.id, token_hash=_hash_token(raw), expires_at=utcnow() + timedelta(hours=1)))
    await db.commit()


async def _rows(db: AsyncSession, event: AuditEvent) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(SecurityAuditLog.event_type == event).order_by(SecurityAuditLog.id)
    return list((await db.execute(only_own_audit_rows(stmt))).scalars().all())


class TestPendingEmailChangeEnds:
    async def test_after_the_emailed_reset(self, client: AsyncClient, db_session: AsyncSession) -> None:
        user = await _person(db_session, "rl_email_reset")
        link = await _pending_link(db_session, user, "rl-email-reset-new@example.com")
        await _reset_link(db_session, user, "rl-email-reset-token")

        reset = await client.post(
            "/api/v1/auth/reset-password/", json={"token": "rl-email-reset-token", "new_password": NEW_PASSWORD}
        )
        assert reset.status_code == 200, reset.text

        resp = await _confirm(client, link)
        assert resp.status_code == 400
        assert _code(resp) == "email_change_link_superseded"
        await db_session.refresh(user)
        assert user.email == "rl_email_reset@example.com"
        [done] = [r for r in await _rows(db_session, AuditEvent.PASSWORD_RESET_COMPLETED) if r.user_id == user.id]
        assert done.details["email_changes_cancelled"] == 1

    async def test_after_an_admin_sign_out_everywhere(
        self, admin_browser_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await _person(db_session, "rl_signout")
        link = await _pending_link(db_session, user, "rl-signout-new@example.com")

        out = await admin_browser_client.post(f"/api/v1/admin/users/{user.id}/sign-out-everywhere/")
        assert out.status_code == 200, out.text

        resp = await _confirm(client, link)
        assert (resp.status_code, _code(resp)) == (400, "email_change_link_superseded")
        [row] = [r for r in await _rows(db_session, AuditEvent.MEMBER_CHANGE) if r.resource_id == user.id]
        assert row.details["email_changes_cancelled"] == 1

    async def test_after_an_admin_password_reset(
        self, admin_browser_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await _person(db_session, "rl_admin_reset")
        link = await _pending_link(db_session, user, "rl-admin-reset-new@example.com")

        reset = await admin_browser_client.post(
            f"/api/v1/admin/users/{user.id}/reset-password/", json={"password": NEW_PASSWORD}
        )
        assert reset.status_code == 200, reset.text

        resp = await _confirm(client, link)
        assert (resp.status_code, _code(resp)) == (400, "email_change_link_superseded")

    async def test_a_link_from_before_the_current_password_is_refused(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await _person(db_session, "rl_older_link")
        link = await _pending_link(db_session, user, "rl-older-link-new@example.com")
        # The password changed after the link was asked for, by a path that left the row alone.
        user.password_changed_at = utcnow() + timedelta(seconds=1)
        await db_session.commit()

        resp = await _confirm(client, link)

        assert (resp.status_code, _code(resp)) == (400, "email_change_link_superseded")
        await db_session.refresh(user)
        assert user.email == "rl_older_link@example.com"


class TestUnusedResetLinkEnds:
    async def test_after_an_admin_sign_out_everywhere(
        self, admin_browser_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await _person(db_session, "rl_reset_signout")
        await _reset_link(db_session, user, "rl-reset-signout-token")

        out = await admin_browser_client.post(f"/api/v1/admin/users/{user.id}/sign-out-everywhere/")
        assert out.status_code == 200, out.text

        resp = await client.post(
            "/api/v1/auth/reset-password/", json={"token": "rl-reset-signout-token", "new_password": NEW_PASSWORD}
        )
        assert (resp.status_code, _code(resp)) == (400, "password_reset_invalid")
        [row] = [r for r in await _rows(db_session, AuditEvent.MEMBER_CHANGE) if r.resource_id == user.id]
        assert row.details["password_resets_cancelled"] == 1


class TestAdminEmailChangeEndsSessions:
    async def test_the_person_is_signed_out(
        self, admin_browser_client: AsyncClient, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        target = await _person(db_session, "rl_admin_email_target")
        bystander = await _person(db_session, "rl_admin_email_bystander")
        sessions = [await _sign_in(client, target.login) for _ in range(2)]
        other = await _sign_in(client, bystander.login)

        with patch(MAIL_DELAY):
            resp = await admin_browser_client.patch(
                f"/api/v1/admin/users/{target.id}/email/", json={"email": "rl-admin-email-new@example.com"}
            )

        assert resp.status_code == 200, resp.text
        assert [await _answer(client, access) for access in sessions] == [401, 401]
        assert await _answer(client, other) == 200
        [row] = [
            r for r in await _rows(db_session, AuditEvent.EMAIL_CHANGED) if r.details["target_user_id"] == target.id
        ]
        assert row.details["revoked_sessions"] == 2

    async def test_an_admin_changing_their_own_address_keeps_their_session(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        admin = await _person(db_session, "rl_admin_self", AdminUserFactory)
        current, browser = await _sign_in_browser(client, admin.login)
        elsewhere = await _sign_in(client, admin.login)

        client.cookies.clear()
        with patch(MAIL_DELAY):
            resp = await client.patch(
                f"/api/v1/admin/users/{admin.id}/email/",
                json={"email": "rl-admin-self-new@example.com"},
                headers=browser,
            )

        assert resp.status_code == 200, resp.text
        assert await _answer(client, current) == 200
        assert await _answer(client, elsewhere) == 401
        [row] = [
            r for r in await _rows(db_session, AuditEvent.EMAIL_CHANGED) if r.details["target_user_id"] == admin.id
        ]
        assert row.details["revoked_sessions"] == 1


class TestAdminSignOutRefusals:
    async def test_an_administrator_cannot_sign_themselves_out_here(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        admin = await _person(db_session, "rl_out_self", AdminUserFactory)
        access, browser = await _sign_in_browser(client, admin.login)

        resp = await client.post(f"/api/v1/admin/users/{admin.id}/sign-out-everywhere/", headers=browser)

        assert (resp.status_code, _code(resp)) == (400, "sign_out_self")
        assert await _answer(client, access) == 200

    async def test_the_anonymous_user_is_refused(
        self, admin_browser_client: AsyncClient, db_session: AsyncSession
    ) -> None:
        from specivo.services.anonymous_user_service import get_anonymous_user

        anonymous = await get_anonymous_user(db_session)
        assert anonymous is not None
        refused = await admin_browser_client.post(f"/api/v1/admin/users/{anonymous.id}/sign-out-everywhere/")
        assert (refused.status_code, _code(refused)) == (403, "anonymous_user_protected")


class TestPasswordChangeEndsLinks:
    async def test_a_voluntary_change_cancels_the_pending_links(
        self, client: AsyncClient, db_session: AsyncSession
    ) -> None:
        user = await _person(db_session, "rl_voluntary")
        link = await _pending_link(db_session, user, "rl-voluntary-new@example.com")
        await _reset_link(db_session, user, "rl-voluntary-reset-token")
        access = await _sign_in(client, user.login)

        changed = await client.post(
            "/api/v1/auth/change-password/",
            json={"current_password": TEST_PASSWORD, "new_password": NEW_PASSWORD},
            headers={"Authorization": f"Bearer {access}"},
        )
        assert changed.status_code == 200, changed.text

        resp = await _confirm(client, link)
        assert (resp.status_code, _code(resp)) == (400, "email_change_link_superseded")
        reset = await client.post(
            "/api/v1/auth/reset-password/",
            json={"token": "rl-voluntary-reset-token", "new_password": "Yet-Another-Passw0rd!"},
        )
        assert (reset.status_code, _code(reset)) == (400, "password_reset_invalid")

    async def test_resend_of_a_change_older_than_the_password_is_refused(self, db_session: AsyncSession) -> None:
        from specivo.core.exceptions import AppError

        user = await _person(db_session, "rl_resend_old")
        await _pending_link(db_session, user, "rl-resend-old-new@example.com")
        # The password changed after the request by a path that left the row alone.
        user.password_changed_at = utcnow() + timedelta(seconds=1)
        await db_session.commit()

        with patch(MAIL_DELAY) as delay, pytest.raises(AppError) as refused:
            await EmailChangeService().resend(db_session, user)

        assert (refused.value.status_code, refused.value.code) == (404, "email_change_no_pending")
        delay.assert_not_called()
