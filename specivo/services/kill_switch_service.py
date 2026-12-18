"""KillSwitchService — graduated agent access revocation.

Its API is not mounted; not yet tested for release.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, cast

from sqlalchemy import ColumnElement, CursorResult, insert, literal, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.auth import ApiKey
from specivo.models.credential import CredentialAuditLog, ExternalSystem, IssuedCredential
from specivo.models.hermes_receiver import HermesReceiver
from specivo.models.kill_switch import KillEvent
from specivo.models.user import User
from specivo.services.audit_principal import principal_details

logger = logging.getLogger(__name__)


async def _revoke_credentials(
    session: AsyncSession,
    now: datetime,
    details: dict[str, Any],
    *where: ColumnElement[bool],
    actor: User | None = None,
) -> None:
    """Revoke the unrevoked credentials matching *where*, with one ``revoked`` audit row each.

    One statement: the UPDATE ... RETURNING feeds an INSERT ... SELECT into
    ``credential_audit_logs`` (system name and agent login copied), so no row
    is loaded into the session however many credentials go. The rows name the
    key's principal when *actor* is known. Credentials already loaded in the
    session are expired afterwards, so they read the new ``revoked_at``.
    """
    if actor is not None:
        details = {**details, "actor_id": actor.id, **principal_details(actor)}
    revoked = (
        update(IssuedCredential)
        .where(IssuedCredential.revoked_at.is_(None), *where)
        .values(revoked_at=now)
        .returning(IssuedCredential.id, IssuedCredential.system_id, IssuedCredential.agent_user_id)
        .cte("revoked")
    )
    rows = (
        select(
            revoked.c.id,
            revoked.c.system_id,
            ExternalSystem.name,
            revoked.c.agent_user_id,
            User.login,
            literal("revoked"),
            literal(details, JSONB),
        )
        .join(ExternalSystem, ExternalSystem.id == revoked.c.system_id)
        .join(User, User.id == revoked.c.agent_user_id)
    )
    columns = ["credential_id", "system_id", "system_name", "agent_user_id", "agent_login", "action", "details"]
    await session.execute(insert(CredentialAuditLog).from_select(columns, rows))
    for obj in list(session.identity_map.values()):
        if isinstance(obj, IssuedCredential):
            session.expire(obj)


class KillSwitchService:
    """Stateless service for kill switch operations."""

    # ------------------------------------------------------------------
    # Snapshots
    # ------------------------------------------------------------------

    async def _snapshot_agent(self, session: AsyncSession, agent_user_id: int) -> dict:
        """Capture current state of an agent's keys and credentials."""
        # Active API keys
        keys_result = await session.execute(
            select(ApiKey).where(
                ApiKey.user_id == agent_user_id,
                ApiKey.is_active.is_(True),
            )
        )
        keys = keys_result.scalars().all()

        # Active credentials
        creds_result = await session.execute(
            select(IssuedCredential).where(
                IssuedCredential.agent_user_id == agent_user_id,
                IssuedCredential.revoked_at.is_(None),
            )
        )
        creds = creds_result.scalars().all()

        return {
            "api_keys": [{"id": k.id, "name": k.name, "key_prefix": k.key_prefix} for k in keys],
            "credentials": [{"id": c.id, "system_id": c.system_id, "scope": c.scope} for c in creds],
            "hermes_receivers": await self._live_receiver_ids(session, HermesReceiver.user_id == agent_user_id),
            "snapshot_at": utcnow().isoformat(),
        }

    @staticmethod
    async def _live_receiver_ids(session: AsyncSession, *where) -> list[int]:
        """Ids of the Hermes receivers matching *where* that accept events now (active, not killed)."""
        stmt = select(HermesReceiver.id).where(
            *where, HermesReceiver.is_active.is_(True), HermesReceiver.killed_at.is_(None)
        )
        return list((await session.execute(stmt)).scalars().all())

    async def _snapshot_system(self, session: AsyncSession, system_id: int) -> dict:
        """Capture current state of credentials for a system."""
        now = utcnow()
        creds_result = await session.execute(
            select(IssuedCredential).where(
                IssuedCredential.system_id == system_id,
                IssuedCredential.revoked_at.is_(None),
                IssuedCredential.expires_at > now,
            )
        )
        creds = creds_result.scalars().all()

        return {
            "credentials": [
                {
                    "id": c.id,
                    "agent_user_id": c.agent_user_id,
                    "scope": c.scope,
                }
                for c in creds
            ],
            "snapshot_at": utcnow().isoformat(),
        }

    async def _snapshot_all(self, session: AsyncSession) -> dict:
        """Capture current state of all service account keys."""
        keys_result = await session.execute(
            select(ApiKey)
            .join(User, ApiKey.user_id == User.id)
            .where(
                User.is_service_account.is_(True),
                ApiKey.is_active.is_(True),
            )
        )
        keys = keys_result.scalars().all()

        service_accounts = select(User.id).where(User.is_service_account.is_(True))
        return {
            "api_keys": [{"id": k.id, "user_id": k.user_id, "name": k.name, "key_prefix": k.key_prefix} for k in keys],
            "hermes_receivers": await self._live_receiver_ids(session, HermesReceiver.user_id.in_(service_accounts)),
            "snapshot_at": utcnow().isoformat(),
        }

    # ------------------------------------------------------------------
    # Kill operations
    # ------------------------------------------------------------------

    async def kill_agent(
        self,
        session: AsyncSession,
        agent_user_id: int,
        triggered_by: str,
        reason: str,
        *,
        actor: User | None = None,
    ) -> KillEvent:
        """Deactivate all API keys for an agent, stop its Hermes receivers and revoke credentials.

        *actor*, when known, is named on the credential history rows with its key's principal.
        """
        snapshot = await self._snapshot_agent(session, agent_user_id)

        # Deactivate all API keys for this agent
        await session.execute(update(ApiKey).where(ApiKey.user_id == agent_user_id).values(is_active=False))

        # Stop its Hermes receivers (killed_at, not the owner's is_active, so unkill can restore them exactly)
        now = utcnow()
        await session.execute(
            update(HermesReceiver)
            .where(HermesReceiver.user_id == agent_user_id, HermesReceiver.killed_at.is_(None))
            .values(killed_at=now)
        )

        # Revoke all active credentials for this agent
        await _revoke_credentials(
            session,
            now,
            {"kill_switch": "agent", "triggered_by": triggered_by},
            IssuedCredential.agent_user_id == agent_user_id,
            actor=actor,
        )

        event = KillEvent(
            level="agent",
            target_type="user",
            target_id=agent_user_id,
            triggered_by=triggered_by,
            trigger_reason=reason,
            snapshot=snapshot,
        )
        session.add(event)
        await session.flush()

        logger.warning(
            "KILL SWITCH: agent user_id=%d killed by %s — %s",
            agent_user_id,
            triggered_by,
            reason,
        )
        return event

    async def kill_system(
        self,
        session: AsyncSession,
        system_id: int,
        triggered_by: str,
        reason: str,
        *,
        actor: User | None = None,
    ) -> KillEvent:
        """Revoke all credentials for an external system."""
        snapshot = await self._snapshot_system(session, system_id)

        await _revoke_credentials(
            session,
            utcnow(),
            {"kill_switch": "system", "triggered_by": triggered_by},
            IssuedCredential.system_id == system_id,
            actor=actor,
        )

        event = KillEvent(
            level="system",
            target_type="external_system",
            target_id=system_id,
            triggered_by=triggered_by,
            trigger_reason=reason,
            snapshot=snapshot,
        )
        session.add(event)
        await session.flush()

        logger.warning(
            "KILL SWITCH: system_id=%d killed by %s — %s",
            system_id,
            triggered_by,
            reason,
        )
        return event

    async def kill_all(
        self,
        session: AsyncSession,
        triggered_by: str,
        reason: str,
        *,
        actor: User | None = None,
    ) -> KillEvent:
        """Deactivate ALL service account API keys, stop their Hermes receivers and revoke ALL credentials."""
        snapshot = await self._snapshot_all(session)

        # Deactivate all API keys belonging to service accounts
        service_account_ids = select(User.id).where(User.is_service_account.is_(True))
        await session.execute(update(ApiKey).where(ApiKey.user_id.in_(service_account_ids)).values(is_active=False))

        # Stop the Hermes receivers of service accounts
        now = utcnow()
        await session.execute(
            update(HermesReceiver)
            .where(HermesReceiver.user_id.in_(service_account_ids), HermesReceiver.killed_at.is_(None))
            .values(killed_at=now)
        )

        # Revoke all active credentials
        await _revoke_credentials(session, now, {"kill_switch": "all", "triggered_by": triggered_by}, actor=actor)

        event = KillEvent(
            level="all",
            target_type=None,
            target_id=None,
            triggered_by=triggered_by,
            trigger_reason=reason,
            snapshot=snapshot,
        )
        session.add(event)
        await session.flush()

        logger.warning(
            "KILL SWITCH: ALL agents killed by %s — %s",
            triggered_by,
            reason,
        )
        return event

    # ------------------------------------------------------------------
    # Unkill
    # ------------------------------------------------------------------

    async def unkill_agent(self, session: AsyncSession, agent_user_id: int) -> int:
        """Re-enable all API keys for an agent and lift the kill on its Hermes receivers.

        Returns the count of reactivated keys. A receiver comes back only as
        its owner left it: one switched off (``is_active``) stays off.
        """
        await session.execute(
            update(HermesReceiver)
            .where(HermesReceiver.user_id == agent_user_id, HermesReceiver.killed_at.is_not(None))
            .values(killed_at=None)
        )
        result = await session.execute(
            update(ApiKey)
            .where(
                ApiKey.user_id == agent_user_id,
                ApiKey.is_active.is_(False),
            )
            .values(is_active=True)
        )
        await session.flush()

        count = int(cast(CursorResult, result).rowcount or 0)
        logger.info("UNKILL: reactivated %d keys for agent user_id=%d", count, agent_user_id)
        return count

    # ------------------------------------------------------------------
    # Listing
    # ------------------------------------------------------------------

    async def list_kill_events(self, session: AsyncSession) -> list[KillEvent]:
        """List all kill events, newest first."""
        stmt = select(KillEvent).order_by(KillEvent.id.desc())
        result = await session.execute(stmt)
        return list(result.scalars().all())
