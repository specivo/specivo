"""CredentialBrokerService — manage external systems, issue/revoke credentials, audit.

Its API is not mounted; not yet tested for release.

An external system can be switched off (``is_active = false``) and on again by
an administrator, both written to the security audit log. While it is off, no
credential is issued for it and the credentials issued earlier do not validate.
Switching it on again restores those that have neither expired nor been
revoked: deactivation is a reversible pause. To take credentials away for good,
revoke them (``revoke_credential``, or the kill switch's ``kill_system``).

A system's secrets are sent apart from its settings, sealed at rest and never
returned; settings and credential scopes that hold a secret are refused
(``specivo.services.external_system_config``). Credentials are issued only to
active agent accounts (service accounts) whose person, if any, is active, for
1 to 1440 minutes, and stop validating once either is no longer active. Issuing and
revoking are written to the security audit log with the actor; a revoke
happens once, and repeating it changes and writes nothing.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import Select, SQLColumnExpression, case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import ScalarSelect

from specivo.core.constants import (
    CREDENTIAL_TOKEN_ENTROPY_BYTES,
    CREDENTIAL_TTL_DEFAULT_MINUTES,
    CREDENTIAL_TTL_MAX_MINUTES,
    CREDENTIAL_TTL_MIN_MINUTES,
    DEFAULT_PAGE_LIMIT,
)
from specivo.core.exceptions import AppError, ConflictError, NotFoundError, ValidationError
from specivo.core.utils import utcnow
from specivo.models.credential import CredentialAuditLog, ExternalSystem, IssuedCredential
from specivo.models.user import User
from specivo.services.audit_principal import principal_details
from specivo.services.external_system_config import (
    find_secret,
    scope_for_check,
    seal_secrets,
    secrets_problem,
    unseal_secrets,
)
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from fastapi import Request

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
    await _log_event(session, event, "external_system", system.id, details, actor, request)


async def _log_credential_event(
    session: AsyncSession,
    event: AuditEvent,
    cred: IssuedCredential,
    system_name: str,
    actor: User,
    request: Request | None,
    **extra: object,
) -> None:
    details: dict[str, object] = {
        "credential_id": cred.id,
        "system_id": cred.system_id,
        "system_name": system_name,
        "agent_user_id": cred.agent_user_id,
        **extra,
    }
    await _log_event(session, event, "issued_credential", cred.id, details, actor, request)


async def _log_event(
    session: AsyncSession,
    event: AuditEvent,
    resource_type: str,
    resource_id: int,
    details: dict[str, object],
    actor: User,
    request: Request | None,
) -> None:
    """Write *event* in the caller's transaction, with the actor and, through a key, its principal.

    Through a key the row names the key (``api_key_id``), its agent session and
    the person the agent acted for (``on_behalf_of``) or ``autonomous``.
    """
    details.update(principal_details(actor))
    api_key_id = getattr(request.state, "api_key_id", None) if request is not None else None
    if api_key_id is not None:
        details.setdefault("api_key_id", api_key_id)
    info = _audit.request_info(request)
    await _audit.log_event(
        session,
        event,
        user_id=actor.id,
        resource_type=resource_type,
        resource_id=resource_id,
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


def _usable_credentials(now: datetime) -> Select[IssuedCredential]:
    """Credentials that validate at *now*.

    Unexpired, unrevoked, of an active system and an active agent whose person
    (``works_for``), if it has one, is active too.
    """
    person = aliased(User)
    return (
        select(IssuedCredential)
        .join(ExternalSystem, ExternalSystem.id == IssuedCredential.system_id)
        .join(User, User.id == IssuedCredential.agent_user_id)
        .outerjoin(person, person.id == User.works_for_id)
        .where(
            IssuedCredential.expires_at > now,
            IssuedCredential.revoked_at.is_(None),
            ExternalSystem.is_active.is_(True),
            User.status == "active",
            or_(User.works_for_id.is_(None), person.status == "active"),
        )
    )


def _refuse_secret(value: object, root: str, hint: str, *, names: bool = True) -> None:
    """Raise 422 ``secret_in_config`` naming the path of a secret in *value*; the value is never shown.

    *names*: refuse secret-looking key names too (False checks values only).
    """
    path = find_secret(value, root, names=names)
    if path is not None:
        raise AppError(
            code="secret_in_config",
            message=f"{path} looks like a secret; {hint}",
            status_code=422,
            field=path,
        )


class ExternalSystemInactiveError(AppError):
    """The external system is switched off: no credential is issued for it."""

    def __init__(self, system: ExternalSystem) -> None:
        super().__init__(
            code="external_system_inactive",
            message=f"External system '{system.name}' is inactive; reactivate it to issue credentials",
            status_code=409,
        )


class CredentialAgentInvalidError(AppError):
    """A credential can only go to an active agent account."""

    def __init__(self, user: User, reason: str) -> None:
        super().__init__(
            code="credential_agent_invalid",
            message=f"User {user.id} cannot receive a credential: {reason}",
            status_code=422,
            field="agent_user_id",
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
        secrets: dict | None = None,
        actor: User,
        request: Request | None = None,
    ) -> ExternalSystem:
        """Register a new external system with its settings and, sealed, its secrets.

        *config* holding a secret is refused (422 ``secret_in_config``), and so
        are malformed or masked *secrets* (422 ``validation_error``).
        """
        secrets = secrets or {}
        _refuse_secret(config, "config", "move it to secrets")
        problem = secrets_problem(secrets, config)
        if problem is not None:
            raise ValidationError(problem, field="secrets")
        existing = await session.execute(select(ExternalSystem).where(ExternalSystem.name == name))
        if existing.scalar_one_or_none() is not None:
            raise ConflictError(f"External system '{name}' already exists")

        system = ExternalSystem(
            system_type=system_type,
            name=name,
            config=config,
            config_secrets_encrypted=seal_secrets(secrets),
            secret_names=sorted(secrets),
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

    @staticmethod
    def system_config(system: ExternalSystem) -> dict:
        """The settings of *system* with its secrets merged in: for the code that talks to it, never a response.

        Raises ``SecretUnreadableError`` when ``SECRET_KEY`` changed since the secrets were stored.
        """
        return {**system.config, **unseal_secrets(system.config_secrets_encrypted)}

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
        """Delete an external system by ID.

        Its credentials go with it; their audit trail stays, with ``system_id``
        NULL and ``system_name`` still naming the system.
        """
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
        ttl_minutes: int = CREDENTIAL_TTL_DEFAULT_MINUTES,
        *,
        actor: User,
        request: Request | None = None,
    ) -> tuple[IssuedCredential, str]:
        """Issue a temporary credential to an active agent account.

        Returns (IssuedCredential, raw_token). The raw token is shown once
        and never stored — only the SHA-256 hash is persisted. A *scope*
        holding a secret value is refused (422 ``secret_in_config``); its key
        names are not checked, as permission maps name ``secrets`` and the like. Audited as
        ``credential_issued`` with *actor*.
        """
        if not CREDENTIAL_TTL_MIN_MINUTES <= ttl_minutes <= CREDENTIAL_TTL_MAX_MINUTES:
            raise ValidationError(
                f"ttl_minutes must be between {CREDENTIAL_TTL_MIN_MINUTES} and {CREDENTIAL_TTL_MAX_MINUTES}",
                field="ttl_minutes",
            )
        _refuse_secret(scope_for_check(scope), "scope", "a scope names what the credential reaches and holds no secret")
        system = await self._share_lock_active_system(session, system_id)
        agent = await self._check_agent(session, agent_user_id)

        raw_token = secrets.token_urlsafe(CREDENTIAL_TOKEN_ENTROPY_BYTES)
        expires_at = utcnow() + timedelta(minutes=ttl_minutes)
        cred = IssuedCredential(
            system_id=system_id,
            agent_user_id=agent_user_id,
            scope=scope,
            token_hash=self._hash_token(raw_token),
            expires_at=expires_at,
        )
        session.add(cred)
        await session.flush()

        session.add(
            CredentialAuditLog(
                credential_id=cred.id,
                system_id=system_id,
                system_name=system.name,
                agent_user_id=agent_user_id,
                agent_login=agent.login,
                action="issued",
                details={"scope": scope, "ttl_minutes": ttl_minutes, "issued_by": actor.id},
            )
        )
        await session.flush()
        await _log_credential_event(
            session,
            AuditEvent.CREDENTIAL_ISSUED,
            cred,
            system.name,
            actor,
            request,
            ttl_minutes=ttl_minutes,
            expires_at=expires_at.isoformat(),
        )
        logger.info(
            "Issued credential %d for agent %d on system %d (TTL=%dm) by user %d",
            cred.id,
            agent_user_id,
            system_id,
            ttl_minutes,
            actor.id,
        )
        return cred, raw_token

    @staticmethod
    async def _share_lock_active_system(session: AsyncSession, system_id: int) -> ExternalSystem:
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
        return system

    @staticmethod
    async def _check_agent(session: AsyncSession, agent_user_id: int) -> User:
        """Return the agent; refuse a user who is missing (404), not an agent, or not active (422).

        An agent that works for a person who is not active is refused too, as
        its keys are (``acting_principal.activate_checked``).
        """
        user = await session.get(User, agent_user_id, populate_existing=True)
        if user is None:
            raise NotFoundError(f"User {agent_user_id} not found", field="agent_user_id")
        if not user.is_service_account or user.is_system_principal:
            raise CredentialAgentInvalidError(user, "not an agent account")
        if user.status != "active":
            raise CredentialAgentInvalidError(user, f"the account is {user.status}")
        if user.works_for_id is not None:
            person = await session.get(User, user.works_for_id, populate_existing=True)
            if person is None or person.status != "active":
                raise CredentialAgentInvalidError(user, "the person it works for is not active")
        return user

    # ------------------------------------------------------------------
    # Revocation
    # ------------------------------------------------------------------

    async def revoke_credential(
        self,
        session: AsyncSession,
        credential_id: int,
        *,
        actor: User,
        request: Request | None = None,
    ) -> IssuedCredential:
        """Revoke a credential immediately; returns it.

        The row is locked, so two revokes cannot both write. A credential that
        is already revoked is returned as it is: its ``revoked_at`` stays and
        nothing is written (the same as switching a system off twice).
        Audited as ``credential_revoked`` with *actor*. A validation that read
        the credential before the revoke committed may still pass that once:
        the revoke takes effect at its commit.
        """
        stmt = (
            select(IssuedCredential, ExternalSystem.name, User.login)
            .join(ExternalSystem, ExternalSystem.id == IssuedCredential.system_id)
            .join(User, User.id == IssuedCredential.agent_user_id)
            .where(IssuedCredential.id == credential_id)
            .with_for_update(of=IssuedCredential)
            .execution_options(populate_existing=True)
        )
        row = (await session.execute(stmt)).one_or_none()
        if row is None:
            raise NotFoundError(f"Credential {credential_id} not found")
        cred, system_name, agent_login = row
        if cred.revoked_at is not None:
            return cred

        cred.revoked_at = utcnow()
        session.add(
            CredentialAuditLog(
                credential_id=cred.id,
                system_id=cred.system_id,
                system_name=system_name,
                agent_user_id=cred.agent_user_id,
                agent_login=agent_login,
                action="revoked",
                details={"revoked_by": actor.id},
            )
        )
        await session.flush()
        await session.refresh(cred)  # load the new updated_at for the caller
        await _log_credential_event(session, AuditEvent.CREDENTIAL_REVOKED, cred, system_name, actor, request)
        logger.info("Revoked credential %d by user %d", credential_id, actor.id)
        return cred

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    async def validate_credential(
        self,
        session: AsyncSession,
        raw_token: str,
    ) -> IssuedCredential | None:
        """Validate a raw token. Returns the credential if valid, None otherwise.

        A credential is valid while it has not expired, has not been revoked,
        its external system is active and its agent account is active. The
        system is read with the credential, so one issued while a deactivation
        was under way still fails here.
        """
        token_hash = self._hash_token(raw_token)
        now = utcnow()

        stmt = _usable_credentials(now).where(IssuedCredential.token_hash == token_hash)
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
        """List unexpired, unrevoked credentials of active systems and active agents."""
        stmt = _usable_credentials(utcnow())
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
        *,
        offset: int = 0,
        limit: int = DEFAULT_PAGE_LIMIT,
    ) -> tuple[list[CredentialAuditLog], int]:
        """One page of audit log entries, newest first, with optional filters; returns (rows, total)."""
        filters = []
        if system_id is not None:
            filters.append(CredentialAuditLog.system_id == system_id)
        if agent_user_id is not None:
            filters.append(CredentialAuditLog.agent_user_id == agent_user_id)
        total = await session.scalar(select(func.count(CredentialAuditLog.id)).where(*filters))
        stmt = (
            select(CredentialAuditLog)
            .where(*filters)
            .order_by(CredentialAuditLog.id.desc())
            .offset(offset)
            .limit(limit)
        )
        result = await session.execute(stmt)
        return list(result.scalars().all()), int(total or 0)
