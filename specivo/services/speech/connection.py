"""The instance's speech service connection: save it, check it, register its webhook, describe it.

Only a global administrator reaches this (the admin API checks it): the
connection decides where meeting recordings may be sent, and with which key.
Two secrets are kept, both ``secret_box`` tokens of their own purposes and never
returned, logged or put in an audit row: the API key the administrator enters,
and the webhook signing secret the service hands out once when Specivo
registers its receiver.

**Saving** (:meth:`SpeechConnectionService.save`) checks the URL, then asks the
service for ``GET /v1/capabilities`` with the key. When that fails, a request
that switches the connection on is refused with the service's error
(``speech_check_failed``, 422) and nothing is saved; a request that leaves it
off is saved, off, with the error kept as the last check. A good check stores
the capabilities snapshot and its time. A key is never sent to another server
than the one it was entered for: changing the URL's scheme, host or port needs
the key again.

**Receiver mode.** ``webhook`` (the default when ``APP_URL`` is a public
address) registers ``{APP_URL}/api/v1/integrations/speech/webhook/`` at the
service with the events ``job.succeeded``, ``job.failed`` and
``job.cancelled`` once the connection is on, and keeps the secret it gets.
``poll`` registers nothing and deletes an endpoint registered before; open jobs
are polled (which also runs in ``webhook`` mode, as a fallback). "Register
again" (:meth:`SpeechConnectionService.reregister_webhook`) registers a new
endpoint with a new secret and deletes the old one: the way to rotate it.
A new endpoint is registered before the old one is deleted, and the old one
only once the row is saved, so a failure leaves the working endpoint in place.

Every save and registration is audited as ``speech_connection_changed``.
"""

from __future__ import annotations

import ipaddress
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import secret_box
from specivo.core.app_url import absolute_url, app_url_problem, is_local_host
from specivo.core.config import get_settings
from specivo.core.exceptions import AppError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.net_safety import Resolver, is_public_address, system_resolver
from specivo.core.utils import utcnow
from specivo.models.speech_connection import (
    RECEIVER_MODES,
    SPEECH_API_KEY_PURPOSE,
    SPEECH_CONNECTION_ID,
    SPEECH_WEBHOOK_SECRET_PURPOSE,
    SpeechConnection,
)
from specivo.models.user import User
from specivo.services.ai_provider_service import check_base_url
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService
from specivo.services.speech.client import SpeechClient, SpeechError, SpeechProtocolError
from specivo.services.speech.handoff import JOB_EVENTS

logger = logging.getLogger(__name__)

#: The receiver's path; :func:`webhook_url` puts ``APP_URL`` and the stealth prefix in front.
WEBHOOK_PATH = "/api/v1/integrations/speech/webhook/"
WEBHOOK_DESCRIPTION = "Specivo"
_KEY_MAX = 1000

#: Tests point every client this module makes at a fake service (``tests/fixtures/speech_service.py``).
transport_override: httpx.AsyncBaseTransport | None = None

_audit = SecurityAuditService()


def make_client(base_url: str, api_key: str) -> SpeechClient:
    """A client of the service at *base_url* with the instance's timeouts (use it with ``async with``)."""
    settings = get_settings()
    return SpeechClient(
        base_url,
        api_key,
        transport=transport_override,
        timeout=settings.speech_request_timeout_seconds,
        transfer_timeout=settings.speech_transfer_timeout_seconds,
    )


def webhook_url() -> str:
    """Where the service posts its events: ``APP_URL`` + the stealth prefix + :data:`WEBHOOK_PATH`."""
    return absolute_url(WEBHOOK_PATH)


def default_receiver_mode() -> str:
    """``webhook`` when ``APP_URL`` is an address others can reach, else ``poll``."""
    return "webhook" if app_url_problem(get_settings().app_url) is None else "poll"


def _origin(url: str) -> tuple[str, str | None, int | None]:
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port


def service_host(url: str | None) -> str | None:
    return urlsplit(url).hostname if url else None


async def _is_private_host(host: str, port: int, resolver: Resolver | None) -> bool:
    """Whether *host* is this machine or names only non-public addresses (a name that does not resolve is not)."""
    if is_local_host(host):
        return True
    try:
        addresses = [ipaddress.ip_address(host.strip("[]"))]
    except ValueError:
        try:
            raw = await (resolver or system_resolver)(host, port)
        except OSError, UnicodeError, ValueError:
            return False
        addresses = [ipaddress.ip_address(a.split("%", 1)[0]) for a in raw]
    return bool(addresses) and not any(is_public_address(a) for a in addresses)


async def check_speech_base_url(value: str, resolver: Resolver | None = None) -> str:
    """The service's base URL as stored: the AI provider rules, ``https`` unless the host is private, no ``/v1``."""
    url = check_base_url(value)
    if url.endswith("/v1"):
        url = url.removesuffix("/v1")
    parts = urlsplit(url)
    if parts.scheme == "http":
        port = parts.port or 80
        if not await _is_private_host(parts.hostname or "", port, resolver):
            raise ValidationError(
                _("Use https:// for a speech service outside your own network; http:// is only for private hosts"),
                field="base_url",
            )
    return url


async def get_connection(session: AsyncSession, *, for_update: bool = False) -> SpeechConnection | None:
    stmt = select(SpeechConnection).where(SpeechConnection.id == SPEECH_CONNECTION_ID)
    if for_update:
        stmt = stmt.with_for_update()
    return await session.scalar(stmt)


def read_api_key(row: SpeechConnection) -> str | None:
    """The stored key in plain text, or None; ``SecretUnreadableError`` after a ``SECRET_KEY`` change."""
    if row.api_key_encrypted is None:
        return None
    return secret_box.decrypt(row.api_key_encrypted, SPEECH_API_KEY_PURPOSE)


def read_webhook_secret(row: SpeechConnection) -> str | None:
    """The stored webhook signing secret, or None; raises as :func:`read_api_key`."""
    if row.webhook_secret_encrypted is None:
        return None
    return secret_box.decrypt(row.webhook_secret_encrypted, SPEECH_WEBHOOK_SECRET_PURPOSE)


class SpeechServiceRefusedError(AppError):
    """The service refused or could not answer a check or a registration: its error, for the administrator."""

    def __init__(self, code: str, message: str, error: SpeechError) -> None:
        super().__init__(code=code, message=message, status_code=422, details={"service": error.as_dict()})


@dataclass(slots=True)
class ConnectionPatch:
    """A save as an administrator sends it. None keeps a field; ``api_key`` "" removes the key."""

    base_url: str | None = None
    api_key: str | None = None
    receiver_mode: str | None = None
    enabled: bool | None = None


@dataclass(slots=True)
class _Check:
    capabilities: dict[str, Any] | None = None
    error: SpeechError | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.capabilities is not None


@dataclass(slots=True)
class _StaleEndpoint:
    """An endpoint to delete at the service once the row is saved (with the key that may delete it)."""

    base_url: str
    api_key: str
    endpoint_id: str


@dataclass(slots=True)
class _Plan:
    """What a save resolved to before anything is written."""

    base_url: str
    api_key: str | None
    key_changed: bool
    receiver_mode: str
    enabled: bool
    check: _Check = field(default_factory=_Check)


def _stored_key(row: SpeechConnection | None) -> str | None:
    if row is None:
        return None
    try:
        return read_api_key(row)
    except secret_box.SecretUnreadableError:
        logger.warning("Speech service API key unreadable (SECRET_KEY changed?); enter it again")
        return None


def _new_key(raw: str) -> str:
    key = raw.strip()
    if len(key) > _KEY_MAX or any(ord(ch) < 32 or ch.isspace() for ch in key):
        raise ValidationError(
            _("The API key is at most %(count)d printable characters without spaces") % {"count": _KEY_MAX},
            field="api_key",
        )
    return key


def _resolve_key(row: SpeechConnection | None, base_url: str, raw: str | None) -> tuple[str | None, bool]:
    """The key to use and whether it changed; the stored one only for the server it was entered for."""
    if raw is not None:
        key = _new_key(raw) or None
        return key, key != _stored_key(row)
    stored = _stored_key(row)
    if row is not None and stored is not None and _origin(row.base_url) != _origin(base_url):
        raise ValidationError(
            _("Enter the API key again: a key is never sent to another server than the one it was entered for"),
            field="api_key",
        )
    return stored, False


def _receiver_mode(row: SpeechConnection | None, value: str | None) -> str:
    if value is None:
        return row.receiver_mode if row is not None else default_receiver_mode()
    if value not in RECEIVER_MODES:
        raise ValidationError(_("The receiver mode is webhook or poll"), field="receiver_mode")
    return value


async def run_check(base_url: str, api_key: str) -> _Check:
    """``GET /v1/capabilities`` with *api_key*: the snapshot, or the service's error."""
    try:
        async with make_client(base_url, api_key) as client:
            return _Check(capabilities=await client.capabilities())
    except SpeechError as exc:
        logger.info("Speech service check failed: %s %s", exc.code, service_host(base_url))
        return _Check(error=exc)


def _record_check(row: SpeechConnection, check: _Check) -> None:
    now = utcnow()
    row.last_check_at = now
    if check.ok:
        row.capabilities = check.capabilities
        row.capabilities_checked_at = now
        row.last_check_error = None
    elif check.error is not None:
        row.last_check_error = check.error.as_dict()


def _check_refused(check: _Check) -> SpeechServiceRefusedError:
    error = check.error or SpeechProtocolError("The service sent no capabilities")
    return SpeechServiceRefusedError(
        "speech_check_failed",
        _("The speech service refused the connection check: %(message)s") % {"message": str(error)},
        error,
    )


def _snapshot(row: SpeechConnection | None) -> dict[str, Any]:
    if row is None:
        return {}
    return {
        "base_url": row.base_url,
        "receiver_mode": row.receiver_mode,
        "enabled": row.enabled,
        "webhook_endpoint_id": row.webhook_endpoint_id,
    }


async def _delete_endpoint(stale: _StaleEndpoint) -> None:
    """Delete an endpoint Specivo no longer uses; best effort (the service turns a failing one off by itself)."""
    try:
        async with make_client(stale.base_url, stale.api_key) as client:
            await client.delete_webhook_endpoint(stale.endpoint_id)
    except SpeechError as exc:
        logger.warning("Speech webhook endpoint %s not deleted at the service: %s", stale.endpoint_id, exc.code)


async def _register_endpoint(row: SpeechConnection, api_key: str) -> None:
    """Register the receiver at the service and keep the new endpoint and secret on *row*."""
    try:
        async with make_client(row.base_url, api_key) as client:
            endpoint = await client.register_webhook_endpoint(
                webhook_url(), list(JOB_EVENTS), description=WEBHOOK_DESCRIPTION
            )
    except SpeechError as exc:
        raise SpeechServiceRefusedError(
            "speech_webhook_registration_failed",
            _("The speech service did not register the webhook: %(message)s") % {"message": str(exc)},
            exc,
        ) from None
    endpoint_id, secret = endpoint.get("id"), endpoint.get("secret")
    if not isinstance(endpoint_id, str) or not isinstance(secret, str) or not secret:
        raise AppError(
            code="speech_webhook_registration_failed",
            message=_("The speech service registered the webhook but sent no id or secret"),
            status_code=422,
        )
    row.webhook_endpoint_id = endpoint_id[:100]
    row.webhook_secret_encrypted = secret_box.encrypt(secret, SPEECH_WEBHOOK_SECRET_PURPOSE)
    row.webhook_registered_at = utcnow()


def _take_endpoint(row: SpeechConnection, api_key: str | None) -> _StaleEndpoint | None:
    """Clear *row*'s endpoint; what to delete at the service afterwards (None without an endpoint or key)."""
    stale = None
    if row.webhook_endpoint_id and api_key:
        stale = _StaleEndpoint(row.base_url, api_key, row.webhook_endpoint_id)
    row.webhook_endpoint_id = None
    row.webhook_secret_encrypted = None
    row.webhook_registered_at = None
    return stale


class SpeechConnectionService:
    """Save, check and register the connection (the caller checked that the actor is a global administrator)."""

    async def save(
        self, session: AsyncSession, patch: ConnectionPatch, actor: User, request: Request | None = None
    ) -> SpeechConnection:
        row = await get_connection(session, for_update=True)
        plan = await self._plan(row, patch)
        if plan.api_key is not None:
            plan.check = await run_check(plan.base_url, plan.api_key)
        if plan.enabled and not plan.check.ok:
            raise _check_refused(plan.check)
        before = _snapshot(row)
        old_key = _stored_key(row)
        if row is None:
            row = SpeechConnection(id=SPEECH_CONNECTION_ID, base_url=plan.base_url)
            session.add(row)
        stale = self._release_endpoint(row, plan, old_key)
        self._apply(row, plan, actor)
        if plan.enabled and plan.receiver_mode == "webhook" and row.webhook_endpoint_id is None and plan.api_key:
            await _register_endpoint(row, plan.api_key)
        await session.flush()
        await self._audit_save(session, row, before, plan, actor, request)
        if stale is not None:
            await _delete_endpoint(stale)
        return row

    async def check(self, session: AsyncSession) -> SpeechConnection:
        """Ask the service for its capabilities now and keep the snapshot or the error; 409 without a key."""
        row, api_key = self._key_or_conflict(await get_connection(session, for_update=True))
        _record_check(row, await run_check(row.base_url, api_key))
        await session.flush()
        return row

    async def reregister_webhook(
        self, session: AsyncSession, actor: User, request: Request | None = None
    ) -> SpeechConnection:
        """Register a new endpoint (a new secret), then delete the old one; 409 outside ``webhook`` mode."""
        row, api_key = self._key_or_conflict(await get_connection(session, for_update=True))
        if row.receiver_mode != "webhook":
            raise AppError(
                code="speech_not_webhook_mode",
                message=_("The connection polls for results; switch it to webhook mode first"),
                status_code=409,
            )
        stale = _take_endpoint(row, api_key)
        await _register_endpoint(row, api_key)
        row.updated_by_id = actor.id
        await session.flush()
        await _audit.log_event(
            session,
            AuditEvent.SPEECH_CONNECTION_CHANGED,
            user_id=actor.id,
            resource_type="speech_connection",
            resource_id=row.id,
            details={
                "action": "webhook_registered",
                "service_host": service_host(row.base_url),
                "receiver_mode": row.receiver_mode,
                "enabled": row.enabled,
                "webhook_registered": True,
            },
            request=request,
        )
        if stale is not None:
            await _delete_endpoint(stale)
        return row

    # -- helpers --------------------------------------------------------------------------------

    @staticmethod
    def _key_or_conflict(row: SpeechConnection | None) -> tuple[SpeechConnection, str]:
        key = _stored_key(row)
        if row is None or key is None:
            raise AppError(
                code="speech_not_configured",
                message=_("Save the speech service URL and API key first"),
                status_code=409,
            )
        return row, key

    @staticmethod
    async def _plan(row: SpeechConnection | None, patch: ConnectionPatch) -> _Plan:
        raw_url = patch.base_url if patch.base_url is not None else (row.base_url if row is not None else None)
        if raw_url is None:
            raise ValidationError(_("Enter the speech service's base URL"), field="base_url")
        base_url = await check_speech_base_url(raw_url)
        api_key, key_changed = _resolve_key(row, base_url, patch.api_key)
        enabled = patch.enabled if patch.enabled is not None else (row.enabled if row is not None else False)
        if enabled and api_key is None:
            raise ValidationError(_("Enter the API key before switching the connection on"), field="api_key")
        return _Plan(
            base_url=base_url,
            api_key=api_key,
            key_changed=key_changed,
            receiver_mode=_receiver_mode(row, patch.receiver_mode),
            enabled=enabled,
        )

    @staticmethod
    def _release_endpoint(row: SpeechConnection, plan: _Plan, old_key: str | None) -> _StaleEndpoint | None:
        """Take the endpoint off the row when it no longer fits: poll mode, or another server."""
        if row.webhook_endpoint_id is None and row.webhook_secret_encrypted is None:
            return None
        if plan.receiver_mode == "poll" or _origin(row.base_url) != _origin(plan.base_url):
            return _take_endpoint(row, old_key)
        return None

    @staticmethod
    def _apply(row: SpeechConnection, plan: _Plan, actor: User) -> None:
        row.base_url = plan.base_url
        if plan.key_changed or plan.api_key is None:
            row.api_key_encrypted = (
                secret_box.encrypt(plan.api_key, SPEECH_API_KEY_PURPOSE) if plan.api_key is not None else None
            )
        row.receiver_mode = plan.receiver_mode
        row.enabled = plan.enabled
        row.updated_by_id = actor.id
        if plan.api_key is None:
            row.last_check_error = None
        else:
            _record_check(row, plan.check)

    @staticmethod
    async def _audit_save(
        session: AsyncSession,
        row: SpeechConnection,
        before: dict[str, Any],
        plan: _Plan,
        actor: User,
        request: Request | None,
    ) -> None:
        after = _snapshot(row)
        changed = sorted(name for name, value in after.items() if before.get(name) != value)
        if plan.key_changed:
            changed.append("api_key")
        details: dict[str, Any] = {
            "action": "saved",
            "changed": changed,
            "enabled": row.enabled,
            "receiver_mode": row.receiver_mode,
            "service_host": service_host(row.base_url),
            "api_key_changed": plan.key_changed,
            "webhook_registered": row.webhook_endpoint_id is not None,
            "check_ok": plan.check.ok,
        }
        if plan.check.error is not None:
            details["check_error_code"] = plan.check.error.code
        await _audit.log_event(
            session,
            AuditEvent.SPEECH_CONNECTION_CHANGED,
            user_id=actor.id,
            resource_type="speech_connection",
            resource_id=row.id,
            details=details,
            request=request,
        )


def describe(row: SpeechConnection | None) -> dict[str, Any]:
    """The connection as the admin API shows it: never the key or the secret, only whether they are there."""
    webhook = {
        "url": webhook_url(),
        "registered": bool(row is not None and row.webhook_endpoint_id),
        "endpoint_id": row.webhook_endpoint_id if row is not None else None,
        "has_secret": bool(row is not None and row.webhook_secret_encrypted),
        "registered_at": row.webhook_registered_at if row is not None else None,
        "last_received_at": row.webhook_last_received_at if row is not None else None,
        "last_rejected_at": row.webhook_last_rejected_at if row is not None else None,
    }
    if row is None:
        return {
            "configured": False,
            "base_url": None,
            "has_api_key": False,
            "receiver_mode": default_receiver_mode(),
            "default_receiver_mode": default_receiver_mode(),
            "enabled": False,
            "webhook": webhook,
            "capabilities": None,
            "capabilities_checked_at": None,
            "last_check": {"ok": None, "at": None, "error": None},
            "updated_at": None,
            "updated_by_id": None,
        }
    return {
        "configured": True,
        "base_url": row.base_url,
        "has_api_key": row.api_key_encrypted is not None,
        "receiver_mode": row.receiver_mode,
        "default_receiver_mode": default_receiver_mode(),
        "enabled": row.enabled,
        "webhook": webhook,
        "capabilities": row.capabilities,
        "capabilities_checked_at": row.capabilities_checked_at,
        "last_check": _last_check(row),
        "updated_at": row.updated_at,
        "updated_by_id": row.updated_by_id,
    }


def _last_check(row: SpeechConnection) -> dict[str, Any]:
    at: datetime | None = row.last_check_at
    if at is None:
        return {"ok": None, "at": None, "error": None}
    return {"ok": row.last_check_error is None, "at": at, "error": row.last_check_error}


__all__ = [
    "WEBHOOK_PATH",
    "ConnectionPatch",
    "SpeechConnectionService",
    "SpeechServiceRefusedError",
    "check_speech_base_url",
    "default_receiver_mode",
    "describe",
    "get_connection",
    "make_client",
    "read_api_key",
    "read_webhook_secret",
    "run_check",
    "webhook_url",
]
