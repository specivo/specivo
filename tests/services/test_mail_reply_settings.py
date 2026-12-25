"""Instance settings and the audited manual revocation service."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import PermissionDeniedError
from specivo.models.security_audit import SecurityAuditLog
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
from tests.factories.user import UserFactory

pytestmark = pytest.mark.service


async def test_defaults_and_invalid_settings(db_session: AsyncSession) -> None:
    defaults = await get_reply_token_settings(db_session)
    assert defaults.keys.generation == 1
    assert defaults.keys.previous_until is None
    assert defaults.ttl_days == 90
    assert defaults.address_template == ""
    await SettingsService().set_many(
        db_session, {KEY_GENERATION: "-1", PREVIOUS_UNTIL: "2026-08-15", TTL_DAYS: "-10", ADDRESS_TEMPLATE: "bad"}
    )
    assert await get_reply_token_settings(db_session) == defaults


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
