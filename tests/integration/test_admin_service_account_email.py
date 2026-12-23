"""An administrator changes a service account's email address directly.

Service accounts have no inbox to confirm a link from, so the admin change
(web form and session-only API) is the way to set their address. It is audited
like the change for a person, skips notices to placeholder addresses that
cannot receive mail, and never applies to system (``$``) accounts. Logins and
addresses carry an ``emsa`` prefix because ``users.email`` is unique and
modules run in parallel.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.browser_binding import BINDING_COOKIE
from specivo.core.exceptions import AppError
from specivo.core.utils import utcnow
from specivo.models.auth import PasswordResetToken
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.auth_service import AuthService, _hash_token
from specivo.services.email_change_service import can_receive_mail
from specivo.services.repository_hooks import get_git_user
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.user import TEST_PASSWORD, AdminUserFactory, ServiceAccountFactory, UserFactory

pytestmark = pytest.mark.integration

DELAY = "specivo.tasks.notifications.send_notification_email.delay"
PLACEHOLDER = "emsa-agent@specivo.invalid"


def _recipients(mock: Any) -> list[str]:
    return [call.args[0] for call in mock.call_args_list]


async def _agent(db: AsyncSession, login: str, email: str = PLACEHOLDER) -> User:
    agent = ServiceAccountFactory.build(login=login, email=email, email_verified_at=None)
    db.add(agent)
    await db.flush()
    return agent


async def _email_events(db: AsyncSession) -> list[SecurityAuditLog]:
    rows = await db.execute(
        only_own_audit_rows(select(SecurityAuditLog)).where(
            SecurityAuditLog.event_type == AuditEvent.EMAIL_CHANGED.value
        )
    )
    return list(rows.scalars().all())


def _csrf_cookie(response: Any) -> str:
    for key, value in response.headers.multi_items():
        if key.lower() == "set-cookie" and value.startswith("csrf_token="):
            return value.split("=", 1)[1].split(";")[0].strip()
    return ""


# ---------------------------------------------------------------------------
# Deliverability helper
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("agent@example.com", True),
        ("agent@specivo.invalid", False),
        ("agent@host.test", False),
        ("agent@host.local", False),
        ("", False),
        (None, False),
    ],
)
def test_can_receive_mail(address: str | None, expected: bool) -> None:
    assert can_receive_mail(address) is expected


# ---------------------------------------------------------------------------
# Admin API
# ---------------------------------------------------------------------------


async def test_api_changes_a_service_account_address(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    admin: User = admin_browser_client.state.user  # type: ignore[attr-defined]
    agent = await _agent(db_session, "emsaagent1")
    with patch(DELAY) as delay:
        resp = await admin_browser_client.patch(
            f"/api/v1/admin/users/{agent.id}/email/", json={"email": "  EMSA-Agent1@Example.com "}
        )
    assert resp.status_code == 200, resp.text
    await db_session.refresh(agent)
    assert agent.email == "EMSA-Agent1@example.com"
    assert agent.email_verified_at is not None
    assert agent.password_hash is None
    # The placeholder cannot receive mail: only the new address is told.
    assert _recipients(delay) == ["EMSA-Agent1@example.com"]
    [event] = await _email_events(db_session)
    assert event.user_id == admin.id
    assert event.details == {
        "by": "admin",
        "target_user_id": agent.id,
        "target_login": "emsaagent1",
        "old_email": PLACEHOLDER,
        "new_email": "EMSA-Agent1@example.com",
        "revoked_sessions": 0,
        "calendar_feeds_revoked": 0,
    }


async def test_api_notifies_both_real_addresses(admin_browser_client: AsyncClient, db_session: AsyncSession) -> None:
    agent = await _agent(db_session, "emsaagent2", email="emsa-agent2@example.com")
    with patch(DELAY) as delay:
        resp = await admin_browser_client.patch(
            f"/api/v1/admin/users/{agent.id}/email/", json={"email": "emsa-agent2-new@example.com"}
        )
    assert resp.status_code == 200, resp.text
    assert set(_recipients(delay)) == {"emsa-agent2@example.com", "emsa-agent2-new@example.com"}


async def test_api_refuses_a_taken_address_case_insensitively(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    agent = await _agent(db_session, "emsaagent3")
    db_session.add(UserFactory.build(login="emsaperson3", email="emsa-person3@example.com"))
    await db_session.flush()
    with patch(DELAY) as delay:
        resp = await admin_browser_client.patch(
            f"/api/v1/admin/users/{agent.id}/email/", json={"email": "EMSA-Person3@example.com"}
        )
    assert resp.status_code == 409
    delay.assert_not_called()
    await db_session.refresh(agent)
    assert agent.email == PLACEHOLDER
    assert await _email_events(db_session) == []


@pytest.mark.parametrize("email", ["not-an-address", "emsa@specivo.invalid", ""])
async def test_api_refuses_an_invalid_address(
    admin_browser_client: AsyncClient, db_session: AsyncSession, email: str
) -> None:
    agent = await _agent(db_session, "emsaagent4")
    resp = await admin_browser_client.patch(f"/api/v1/admin/users/{agent.id}/email/", json={"email": email})
    assert resp.status_code == 422
    await db_session.refresh(agent)
    assert agent.email == PLACEHOLDER


async def test_api_refuses_a_non_admin(auth_client: AsyncClient, db_session: AsyncSession) -> None:
    agent = await _agent(db_session, "emsaagent5")
    resp = await auth_client.patch(f"/api/v1/admin/users/{agent.id}/email/", json={"email": "emsa5@example.com"})
    assert resp.status_code == 403
    await db_session.refresh(agent)
    assert agent.email == PLACEHOLDER


async def test_api_refuses_an_admin_api_key(db_session: AsyncSession, client: AsyncClient) -> None:
    from specivo.services.api_key_service import ApiKeyService

    admin = AdminUserFactory.build(login="emsakeyadmin", status="active")
    db_session.add(admin)
    await db_session.flush()
    _, raw = await ApiKeyService().create_key(db_session, user_id=admin.id, name="emsa")
    agent = await _agent(db_session, "emsaagent6")
    resp = await client.patch(
        f"/api/v1/admin/users/{agent.id}/email/",
        json={"email": "emsa6@example.com"},
        headers={"Authorization": f"Bearer {raw}"},
    )
    assert resp.status_code == 403
    await db_session.refresh(agent)
    assert agent.email == PLACEHOLDER


async def test_api_refuses_a_system_account(admin_browser_client: AsyncClient, db_session: AsyncSession) -> None:
    git = await get_git_user(db_session)
    old = git.email
    with patch(DELAY) as delay:
        resp = await admin_browser_client.patch(
            f"/api/v1/admin/users/{git.id}/email/", json={"email": "emsa-git@example.com"}
        )
    assert resp.status_code == 403
    delay.assert_not_called()
    await db_session.refresh(git)
    assert git.email == old


# ---------------------------------------------------------------------------
# Admin user page
# ---------------------------------------------------------------------------


async def test_page_shows_the_form_for_a_service_account(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    agent = await _agent(db_session, "emsaagent7")
    page = await admin_browser_client.get(f"/admin/users/{agent.id}/")
    assert page.status_code == 200
    assert f'action="/admin/users/{agent.id}/email/"' in page.text
    assert "A service account has no inbox to confirm from" in page.text


async def test_page_hides_the_form_for_a_system_account(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    git = await get_git_user(db_session)
    page = await admin_browser_client.get(f"/admin/users/{git.id}/")
    assert page.status_code == 200
    assert f'action="/admin/users/{git.id}/email/"' not in page.text


async def test_web_form_changes_a_service_account_address(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    admin: User = admin_browser_client.state.user  # type: ignore[attr-defined]
    agent = await _agent(db_session, "emsaagent8")
    with patch(DELAY) as delay:
        resp = await admin_browser_client.post(
            f"/admin/users/{agent.id}/email/", data={"email": "emsa-agent8@example.com"}, follow_redirects=False
        )
    assert resp.status_code == 303, resp.text
    assert resp.headers["location"].endswith("?account=email_changed_new_only")
    assert _recipients(delay) == ["emsa-agent8@example.com"]
    await db_session.refresh(agent)
    assert agent.email == "emsa-agent8@example.com"
    [event] = await _email_events(db_session)
    assert event.user_id == admin.id
    assert event.details["target_user_id"] == agent.id
    page = await admin_browser_client.get(resp.headers["location"])
    assert "A notice went to the new address; the old one cannot receive mail." in page.text


async def test_web_form_with_a_real_old_address_reports_both_notices(
    admin_browser_client: AsyncClient, db_session: AsyncSession
) -> None:
    agent = await _agent(db_session, "emsaagent9", email="emsa-agent9@example.com")
    with patch(DELAY):
        resp = await admin_browser_client.post(
            f"/admin/users/{agent.id}/email/", data={"email": "emsa-agent9-new@example.com"}, follow_redirects=False
        )
    assert resp.headers["location"].endswith("?account=email_changed")


@pytest.mark.parametrize(
    ("email", "code"),
    [
        ("emsa-person10@example.com", "email_taken"),
        ("bad", "email_invalid"),
        ("emsa@specivo.invalid", "email_invalid"),
        ("emsa-agent10@example.com", "email_same"),
    ],
)
async def test_web_form_errors(
    admin_browser_client: AsyncClient, db_session: AsyncSession, email: str, code: str
) -> None:
    agent = await _agent(db_session, "emsaagent10", email="emsa-agent10@example.com")
    db_session.add(UserFactory.build(login="emsaperson10", email="emsa-person10@example.com"))
    await db_session.flush()
    resp = await admin_browser_client.post(
        f"/admin/users/{agent.id}/email/", data={"email": email}, follow_redirects=False
    )
    assert resp.status_code == 303
    assert resp.headers["location"].endswith(f"?account={code}")
    await db_session.refresh(agent)
    assert agent.email == "emsa-agent10@example.com"


async def test_web_form_refuses_a_system_account(admin_browser_client: AsyncClient, db_session: AsyncSession) -> None:
    git = await get_git_user(db_session)
    old = git.email
    resp = await admin_browser_client.post(
        f"/admin/users/{git.id}/email/", data={"email": "emsa-git@example.com"}, follow_redirects=False
    )
    assert resp.status_code == 303
    assert resp.headers["location"].endswith("?account=email_system")
    await db_session.refresh(git)
    assert git.email == old


async def test_web_form_refuses_a_non_admin(auth_client: AsyncClient, db_session: AsyncSession) -> None:
    agent = await _agent(db_session, "emsaagent11")
    resp = await auth_client.post(
        f"/admin/users/{agent.id}/email/", data={"email": "emsa11@example.com"}, follow_redirects=False
    )
    assert resp.status_code in (302, 303, 403)
    await db_session.refresh(agent)
    assert agent.email == PLACEHOLDER


async def test_web_form_needs_the_csrf_token(client: AsyncClient, db_session: AsyncSession) -> None:
    admin = AdminUserFactory.build(login="emsacsrfadmin", status="active")
    db_session.add(admin)
    agent = await _agent(db_session, "emsaagent12")
    csrf = _csrf_cookie(await client.get("/api/v1/health/"))
    login = await client.post("/api/v1/auth/login/", json={"login": admin.login, "password": TEST_PASSWORD})
    assert login.status_code == 200, login.text
    cookies = {"csrf_token": csrf}
    for key, value in login.headers.multi_items():
        for name in ("access_token", BINDING_COOKIE):  # the browser binding: a session-only admin action
            if key.lower() == "set-cookie" and value.startswith(f"{name}="):
                cookies[name] = value.split("=", 1)[1].split(";")[0]

    url = f"/admin/users/{agent.id}/email/"
    refused = await client.post(url, data={"email": "emsa12@example.com"}, cookies=cookies, follow_redirects=False)
    assert refused.status_code == 403
    await db_session.refresh(agent)
    assert agent.email == PLACEHOLDER

    with patch(DELAY):
        accepted = await client.post(
            url, data={"email": "emsa12@example.com", "csrf_token": csrf}, cookies=cookies, follow_redirects=False
        )
    assert accepted.status_code == 303, accepted.text
    await db_session.refresh(agent)
    assert agent.email == "emsa12@example.com"


# ---------------------------------------------------------------------------
# A real address on a service account hands out no password
# ---------------------------------------------------------------------------


async def test_password_reset_is_not_sent_to_a_service_account(db_session: AsyncSession) -> None:
    agent = await _agent(db_session, "emsaagent13", email="emsa-agent13@example.com")
    with patch("specivo.services.auth_service.send_notification_email") as email:
        result = await AuthService().request_password_reset(db_session, email="emsa-agent13@example.com")
    assert result is None
    email.delay.assert_not_called()
    await db_session.refresh(agent)
    assert agent.password_hash is None


async def test_an_old_reset_token_cannot_give_a_service_account_a_password(db_session: AsyncSession) -> None:
    agent = await _agent(db_session, "emsaagent14", email="emsa-agent14@example.com")
    agent.status = "locked"
    raw = "emsa-stray-reset-token"
    db_session.add(
        PasswordResetToken(user_id=agent.id, token_hash=_hash_token(raw), expires_at=utcnow() + timedelta(hours=1))
    )
    await db_session.flush()
    with pytest.raises(AppError) as exc:
        await AuthService().reset_password_with_token(db_session, raw, "a-long-new-password-1234")
    assert exc.value.code == "password_reset_invalid"
    await db_session.refresh(agent)
    assert agent.password_hash is None
    assert agent.status == "locked"
