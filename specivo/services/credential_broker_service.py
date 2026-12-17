"""CredentialBrokerService — manage external systems, issue/revoke credentials, audit.

Its API is not mounted; not yet tested for release.

An external system can be switched off (``is_active = false``) and on again by
an administrator, both written to the security audit log. While it is off, no
credential is issued for it and the credentials issued earlier do not validate.
Switching it on again restores those that have neither expired nor been
revoked: deactivation is a reversible pause. To take credentials away for good,
revoke them (``revoke_credential``, or the kill switch's ``kill_system``).
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy import SQLColumnExpression, case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import ScalarSelect

from specivo.core.constants import CREDENTIAL_TOKEN_ENTROPY_BYTES
from specivo.core.exceptions import AppError, ConflictError, NotFoundError
from specivo.core.utils import utcnow
from specivo.models.credential import CredentialAuditLog, ExternalSystem, IssuedCredential
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from fastapi import Request

    from specivo.models.user import User

logger = logging.getLogger(__name__)

_audit = SecurityAuditService()


async def _log_system_event(
    session: AsyncSession,
    event: AuditEvent,
    system: ExternalSystem,
    actor: User,
    request: Request | None,
    *,
    credentials: int | None = None,
) -> None:
    details: dict[str, object] = {"system_id": system.id, "name": system.name, "system_type": system.system_type}
    if credentials is not None:
        details["credentials"] = credentials
    api_key_id = getattr(request.state, "api_key_id", None) if request is not None else None
    if api_key_id is not None:
        details["api_key_id"] = api_key_id
    info = _audit.request_info(request)
    await _audit.log_event(
        session,
        event,
        user_id=actor.id,
        resource_type="external_system",
        resource_id=system.id,
        details=details,
        ip_address=info["ip_address"],
        request_id=info["request_id"],
        user_agent=info["user_agent"],
    )


def _live_credential_count(system_id: int | SQLColumnExpression[int]) -> ScalarSelect[int]:
    return (
        select(func.count(IssuedCredential.id))
        .where(
            IssuedCredential.system_id == system_id,
            IssuedCredential.expires_at > utcnow(),
            IssuedCredential.revoked_at.is_(None),
        )
        .scalar_subquery()
    )


class ExternalSystemInactiveError(AppError):
    """The external system is switched off: no credential is issued for it."""

    def __init__(self, system: ExternalSystem) -> None:
        super().__init__(
            code="external_system_inactive",
            message=f"External system '{system.name}' is inactive; reactivate it to issue credentials",
            status_code=409,
        )


class CredentialBrokerService:
    """Stateless service for credential brokering."""

    # ------------------------------------------------------------------
    # External Systems
    # ------------------------------------------------------------------

    async def register_system(
        self,
        session: AsyncSession,
        system_type: str,
        name: str,
        config: dict,
        *,
        actor: User,
        request: Request | None = None,
    ) -> ExternalSystem:
        """Register a new external system."""
        existing = await session.execute(select(ExternalSystem).where(ExternalSystem.name == name))
        if existing.scalar_one_or_none() is not None:
            raise ConflictError(f"External system '{name}' already exists")

        system = ExternalSystem(
            system_type=system_type,
            name=name,
            config=config,
            is_active=True,
        )
        try:
            async with session.begin_nested():
                session.add(system)
                await session.flush()
        except IntegrityError as exc:
            raise ConflictError(f"External system '{name}' already exists") from exc
        await _log_system_event(session, AuditEvent.EXTERNAL_SYSTEM_REGISTERED, system, actor, request)
        logger.info("Registered external system %d: %s (%s)", system.id, name, system_type)
        return system

    async def list_systems(self, session: AsyncSession) -> list[ExternalSystem]:
        """List all external systems ordered by name."""
        stmt = select(ExternalSystem).order_by(ExternalSystem.name)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def deactivate_system(
        self,
        session: AsyncSession,
        system_id: int,
        actor: User,
        request: Request | None = None,
    ) -> ExternalSystem:
        """Switch a system off: no new credentials, and the issued ones stop validating.

        Audited as ``external_system_deactivated``. A system that is already off
        is returned as it is, and nothing is written.
        """
        system, _ = await self._set_active(session, system_id, False, actor, request)
        return system

    async def reactivate_system(
        self,
        session: AsyncSession,
        system_id: int,
        actor: User,
        request: Request | None = None,
    ) -> tuple[ExternalSystem, int]:
        """Switch a system on again; its unexpired, unrevoked credentials validate again.

        Audited as ``external_system_reactivated``. A system that is already on
        is returned with zero restored credentials, and nothing is written.
        """
        return await self._set_active(session, system_id, True, actor, request)

    async def _set_active(
        self,
        session: AsyncSession,
        system_id: int,
        active: bool,
        actor: User,
        request: Request | None,
    ) -> tuple[ExternalSystem, int]:
        system = await self._lock_system(session, system_id)
        if system.is_active is active:
            return system, 0
        system.is_active = active
        await session.flush()
        await session.refresh(system)  # load the new updated_at for the caller
        event = AuditEvent.EXTERNAL_SYSTEM_REACTIVATED if active else AuditEvent.EXTERNAL_SYSTEM_DEACTIVATED
        affected = (await session.execute(select(_live_credential_count(system.id)))).scalar_one()
        await _log_system_event(session, event, system, actor, request, credentials=affected)
        logger.info("External system %d %s by user %d", system.id, "reactivated" if active else "deactivated", actor.id)
        return system, affected

    async def preview_reactivation(self, session: AsyncSession, system_id: int) -> int:
        """Return the number of credentials a reactivation would restore now."""
        count = case((ExternalSystem.is_active, 0), else_=_live_credential_count(ExternalSystem.id))
        restorable = await session.scalar(select(count).where(ExternalSystem.id == system_id))
        if restorable is None:
            raise NotFoundError(f"External system {system_id} not found")
        return int(restorable)

    @staticmethod
    async def _lock_system(session: AsyncSession, system_id: int) -> ExternalSystem:
        stmt = (
            select(ExternalSystem)
            .where(ExternalSystem.id == system_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        system = (await session.execute(stmt)).scalar_one_or_none()
        if system is None:
            raise NotFoundError(f"External system {system_id} not found")
        return system

    async def delete_system(
        self, session: AsyncSession, system_id: int, actor: User, request: Request | None = None
    ) -> None:
        """Delete an external system by ID."""
        system = await self._lock_system(session, system_id)
        await session.delete(system)
        await session.flush()
        await _log_system_event(session, AuditEvent.EXTERNAL_SYSTEM_DELETED, system, actor, request)
        logger.info("Deleted external system %d", system_id)

    # ------------------------------------------------------------------
    # Credential Issuance
    # ------------------------------------------------------------------

    @staticmethod
    def _hash_token(raw_token: str) -> str:
        """Return SHA-256 hex digest of a raw token."""
        return hashlib.sha256(raw_token.encode()).hexdigest()

    async def issue_credential(
        self,
        session: AsyncSession,
        system_id: int,
        agent_user_id: int,
        scope: dict,
        ttl_minutes: int = 60,
    ) -> tuple[IssuedCredential, str]:
        """Issue a temporary credential.

        Returns (IssuedCredential, raw_token). The raw token is shown once
        and never stored — only the SHA-256 hash is persisted.
        """
        # FOR SHARE: waits for a deactivation under way (FOR UPDATE in ``_set_active``),
        # so no credential is issued for a system that is being switched off.
        stmt = (
            select(ExternalSystem)
            .where(ExternalSystem.id == system_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        system = (await session.execute(stmt)).scalar_one_or_none()
        if system is None:
            raise NotFoundError(f"External system {system_id} not found")
        if not system.is_active:
            raise ExternalSystemInactiveError(system)

        raw_token = secrets.token_urlsafe(CREDENTIAL_TOKEN_ENTROPY_BYTES)
        token_hash = self._hash_token(raw_token)
        expires_at = utcnow() + timedelta(minutes=ttl_minutes)

        cred = IssuedCredential(
            system_id=system_id,
            agent_user_id=agent_user_id,
            scope=scope,
            token_hash=token_hash,
            expires_at=expires_at,
        )
        session.add(cred)
        await session.flush()

        # Audit log
        audit = CredentialAuditLog(
            credential_id=cred.id,
            system_id=system_id,
            agent_user_id=agent_user_id,
            action="issued",
            details={"scope": scope, "ttl_minutes": ttl_minutes},
        )
        session.add(audit)
        await session.flush()

        logger.info(
            "Issued credential %d for agent %d on system %d (TTL=%dm)",
            cred.id,
            agent_user_id,
            system_id,
            ttl_minutes,
        )
        return cred, raw_token

    # ------------------------------------------------------------------
    # Revocation
    # ------------------------------------------------------------------

    async def revoke_credential(
        self,
        session: AsyncSession,
        credential_id: int,
        actor_user_id: int,
    ) -> None:
        """Revoke a credential immediately."""
        cred = await session.get(IssuedCredential, credential_id)
        if cred is None:
            raise NotFoundError(f"Credential {credential_id} not found")

        now = utcnow()
        cred.revoked_at = now

        # Audit log
        audit = CredentialAuditLog(
            credential_id=cred.id,
            system_id=cred.system_id,
            agent_user_id=cred.agent_user_id,
            action="revoked",
            details={"revoked_by": actor_user_id},
        )
        session.add(audit)
        await session.flush()

        logger.info("Revoked credential %d by user %d", credential_id, actor_user_id)

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    async def validate_credential(
        self,
        session: AsyncSession,
        raw_token: str,
    ) -> IssuedCredential | None:
        """Validate a raw token. Returns the credential if valid, None otherwise.

        A credential is valid while it has not expired, has not been revoked and
        its external system is active. The system is read with the credential,
        so one issued while a deactivation was under way still fails here.
        """
        token_hash = self._hash_token(raw_token)
        now = utcnow()

        stmt = (
            select(IssuedCredential)
            .join(ExternalSystem, ExternalSystem.id == IssuedCredential.system_id)
            .where(
                IssuedCredential.token_hash == token_hash,
                IssuedCredential.expires_at > now,
                IssuedCredential.revoked_at.is_(None),
                ExternalSystem.is_active.is_(True),
            )
        )
        result = await session.execute(stmt)
        return result.scalar_one_or_none()

    # ------------------------------------------------------------------
    # Listing
    # ------------------------------------------------------------------

    async def list_active_credentials(
        self,
        session: AsyncSession,
        system_id: int | None = None,
    ) -> list[IssuedCredential]:
        """List unexpired, unrevoked credentials of active systems."""
        now = utcnow()
        stmt = (
            select(IssuedCredential)
            .join(ExternalSystem, ExternalSystem.id == IssuedCredential.system_id)
            .where(
                IssuedCredential.expires_at > now,
                IssuedCredential.revoked_at.is_(None),
                ExternalSystem.is_active.is_(True),
            )
        )
        if system_id is not None:
            stmt = stmt.where(IssuedCredential.system_id == system_id)
        stmt = stmt.order_by(IssuedCredential.id)
        result = await session.execute(stmt)
        return list(result.scalars().all())

    async def list_audit_logs(
        self,
        session: AsyncSession,
        system_id: int | None = None,
        agent_user_id: int | None = None,
    ) -> list[CredentialAuditLog]:
        """List audit log entries with optional filters."""
        stmt = select(CredentialAuditLog).order_by(CredentialAuditLog.id.desc())
        if system_id is not None:
            stmt = stmt.where(CredentialAuditLog.system_id == system_id)
        if agent_user_id is not None:
            stmt = stmt.where(CredentialAuditLog.agent_user_id == agent_user_id)
        result = await session.execute(stmt)
        return list(result.scalars().all())
