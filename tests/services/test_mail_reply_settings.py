"""Instance settings and the audited manual revocation service."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import mail_reply_token
from specivo.core.exceptions import AppError, PermissionDeniedError
from specivo.core.utils import utcnow
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import acting_principal
from specivo.services.inbound_mail.settings_admin import SettingsChange, save
from specivo.services.mail_reply_revocation import revoke_mail_reply_addresses
from specivo.services.mail_reply_settings import (
    ADDRESS_TEMPLATE,
    KEY_GENERATION,
    PREVIOUS_UNTIL,
    TTL_DAYS,
    get_reply_token_settings,
)
from specivo.services.security_audit_service import AuditEvent
from specivo.services.settings_service import SettingsService
from tests.factories.user import AdminUserFactory, UserFactory

pytestmark = pytest.mark.service


async def test_defaults_and_invalid_settings(db_session: AsyncSession) -> None:
    defaults = await get_reply_token_settings(db_session)
    assert defaults.keys.generation == 1
    assert defaults.keys.previous_until is None
    assert defaults.ttl_days == 90
    assert defaults.address_template == ""
    await SettingsService().set_many(
        db_session, {KEY_GENERATION: "-1", PREVIOUS_UNTIL: "2026-08-15", ADDRESS_TEMPLATE: "bad"}
    )
    parsed = await get_reply_token_settings(db_session)
    assert parsed.keys.previous_until == datetime(2026, 8, 15, tzinfo=UTC)
    assert parsed.keys.generation == defaults.keys.generation
    assert parsed.address_template == defaults.address_template


@pytest.mark.parametrize("raw", ["-10", "never"])
async def test_invalid_ttl_is_reported(db_session: AsyncSession, raw: str) -> None:
    await SettingsService().set_many(db_session, {TTL_DAYS: raw})
    with pytest.raises(ValueError, match="reply_token_ttl_days"):
        await get_reply_token_settings(db_session)


async def test_settings_read_does_not_load_unrelated_settings(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SettingsService, "get_all", AsyncMock(side_effect=AssertionError("unscoped read")))
    assert (await get_reply_token_settings(db_session)).ttl_days == 90


async def test_read_rotation_settings(db_session: AsyncSession) -> None:
    template = "notifications+{token}@example.org"
    await SettingsService().set_many(
        db_session,
        {KEY_GENERATION: "2", PREVIOUS_UNTIL: "2026-08-15T10:00:00+02:00", TTL_DAYS: "0", ADDRESS_TEMPLATE: template},
    )
    settings = await get_reply_token_settings(db_session)
    assert settings.keys.generation == 2
    assert settings.keys.previous_until == datetime(2026, 8, 15, 8, tzinfo=UTC)
    assert settings.ttl_days == 0
    assert settings.address_template == template


async def test_rotating_without_confirming_grace_revokes_the_previous_key(db_session: AsyncSession) -> None:
    admin = AdminUserFactory.build()
    db_session.add(admin)
    await db_session.flush()
    now = utcnow()
    first = SettingsChange(
        enabled=True,
        reply_enabled=True,
        reply_address_template="replies+{token}@example.org",
        reply_project_default="off",
        reply_token_ttl_days=90,
        from_match="required",
        auth_results="when_present",
        authserv_ids=("mx.example.org",),
        rejection_notices="on",
        reply_key_generation=2,
        reply_key_previous_until=now + timedelta(days=7),
        confirm_previous_key_grace=True,
    )
    assert not (await save(db_session, first, actor=admin)).errors
    issued = await get_reply_token_settings(db_session)
    assert issued.keys.previous_until == first.reply_key_previous_until
    token = mail_reply_token.issue(admin.id, 1, 0, 0, now, issued.keys)
    assert token is not None

    rotation = replace(first, reply_key_generation=3, confirm_previous_key_grace=False)
    assert not (await save(db_session, rotation, actor=admin)).errors
    current = await get_reply_token_settings(db_session)
    assert mail_reply_token.verify(token, 0, now, current.ttl_days, current.keys) == mail_reply_token.Verdict.BAD_MAC
    assert current.keys.previous_until is None


async def test_manual_revocation_is_authorized_and_audited(db_session: AsyncSession) -> None:
    target, outsider = UserFactory.build(), UserFactory.build()
    db_session.add_all([target, outsider])
    await db_session.flush()
    with pytest.raises(PermissionDeniedError):
        await revoke_mail_reply_addresses(db_session, target, outsider)
    assert target.mail_reply_epoch == 0

    await revoke_mail_reply_addresses(db_session, target, target)
    await db_session.refresh(target)
    assert target.mail_reply_epoch == 1
    event = (
        await db_session.execute(
            select(SecurityAuditLog).where(
                SecurityAuditLog.event_type == AuditEvent.MAIL_REPLY_ADDRESSES_REVOKED,
                SecurityAuditLog.resource_id == target.id,
            )
        )
    ).scalar_one()
    assert event.user_id == target.id
    assert event.resource_type == "user"


async def test_admin_can_revoke_someone_elses_reply_addresses_with_request_origin(db_session: AsyncSession) -> None:
    target, admin = UserFactory.build(), AdminUserFactory.build()
    db_session.add_all([target, admin])
    await db_session.flush()
    request = Request(
        {
            "type": "http",
            "headers": [(b"user-agent", b"Example Browser")],
            "client": ("192.0.2.10", 12345),
        }
    )
    context = acting_principal.start_context()
    try:
        acting_principal.sign_in(admin)
        await revoke_mail_reply_addresses(db_session, target, admin, request=request)
    finally:
        acting_principal.end_context(context)
    await db_session.refresh(target)
    assert target.mail_reply_epoch == 1
    row = (
        await db_session.execute(
            select(SecurityAuditLog).where(
                SecurityAuditLog.event_type == AuditEvent.MAIL_REPLY_ADDRESSES_REVOKED,
                SecurityAuditLog.resource_id == target.id,
            )
        )
    ).scalar_one()
    assert (row.user_id, row.resource_type) == (admin.id, "user")
    assert (row.ip_address, row.user_agent) == ("192.0.2.10", "Example Browser")


@pytest.mark.parametrize("own_addresses", [False, True])
async def test_api_key_cannot_revoke_reply_addresses(db_session: AsyncSession, own_addresses: bool) -> None:
    target, admin = UserFactory.build(), AdminUserFactory.build()
    db_session.add_all([target, admin])
    await db_session.flush()
    target = admin if own_addresses else target
    with acting_principal.bound(acting_principal.ActingPrincipal(actor_id=admin.id, api_key_id=1)):
        with pytest.raises(AppError) as error:
            await revoke_mail_reply_addresses(db_session, target, admin)
    assert error.value.code == "api_key_not_allowed"
    assert target.mail_reply_epoch == 0
