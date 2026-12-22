"""SCIM adopting an account whose email was never proven revokes its calendar feeds with its other credentials.

The feeds belong to whoever set the account up, not to the person the IdP provisions, so they end with the
password, sessions and API keys; the count is in the ``sessions_revoked`` audit entry.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.calendar_feed import CalendarFeed
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.services.scim.users import SCIM_ADOPTED_UNVERIFIED_REASON
from specivo.services.security_audit_service import AuditEvent
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration.feed_helpers import make_feed
from tests.integration.scim.conftest import ScimClient, user_body

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


async def test_adopting_an_unverified_account_revokes_its_feeds(scim: ScimClient, db_session: AsyncSession) -> None:
    squatter = User(login="scfsquat", email="scf-squat@example.com", display_name="Squatter", password_hash="x")
    db_session.add(squatter)
    await db_session.commit()
    for name in ("Phone", "Laptop"):
        await make_feed(db_session, squatter, name=name)

    assert (await scim.post("/Users", user_body("scf-squat@example.com"))).status_code == 201

    active = await db_session.scalar(
        select(CalendarFeed.id).where(CalendarFeed.user_id == squatter.id, CalendarFeed.revoked_at.is_(None))
    )
    assert active is None
    rows = (
        (
            await db_session.execute(
                only_own_audit_rows(select(SecurityAuditLog)).where(
                    SecurityAuditLog.event_type == AuditEvent.SESSIONS_REVOKED
                )
            )
        )
        .scalars()
        .all()
    )
    adopted = [r for r in rows if r.details["reason"] == SCIM_ADOPTED_UNVERIFIED_REASON]
    assert [r.details["calendar_feeds_revoked"] for r in adopted] == [2]
