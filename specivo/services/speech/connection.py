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

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import secret_box
from specivo.core.app_url import absolute_url, app_url_host, app_url_problem
from specivo.core.config import get_settings
from specivo.core.exceptions import AppError, ValidationError
from specivo.core.i18n import gettext as _
from specivo.core.net_safety import Resolver, is_blocked_literal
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
from specivo.services.speech.client import RetryPolicy, SpeechClient, SpeechError, SpeechProtocolError
from specivo.services.speech.handoff import JOB_EVENTS
from specivo.services.speech.transport import PROBLEMS, PinnedTransport, loopback_allowed, resolve, target_problem

logger = logging.getLogger(__name__)

#: The receiver's path; :func:`webhook_url` puts ``APP_URL`` and the stealth prefix in front.
WEBHOOK_PATH = "/api/v1/integrations/speech/webhook/"
WEBHOOK_DESCRIPTION = "Specivo"
_KEY_MAX = 1000

#: Tests point every client this module makes at a fake service (``tests/fixtures/speech_service.py``),
#: and give host names an address with ``resolver``; the target checks of :class:`PinnedTransport` still apply.
transport_override: httpx.AsyncBaseTransport | None = None
resolver: Resolver | None = None

_audit = SecurityAuditService()


def make_client(base_url: str, api_key: str, *, retry: RetryPolicy | None = None) -> SpeechClient:
    """A client of the service at *base_url* with the instance's timeouts (use it with ``async with``)."""
    settings = get_settings()
    inner = transport_override or httpx.AsyncHTTPTransport(retries=0)
    return SpeechClient(
        base_url,
        api_key,
        transport=PinnedTransport(inner, resolver=resolver),
        timeout=settings.speech_request_timeout_seconds,
        transfer_timeout=settings.speech_transfer_timeout_seconds,
        retry=retry or RetryPolicy(),
    )


def webhook_url() -> str:
    """Where the service posts its events: ``APP_URL`` + the stealth prefix + :data:`WEBHOOK_PATH`."""
    return absolute_url(WEBHOOK_PATH)


def default_receiver_mode() -> str:
    """``webhook`` when ``APP_URL`` is an address others can reach, else ``poll``.

    Not reachable: unset, this machine, or a private IP literal (the service
    refuses receivers on private addresses unless its operator allows them).
    A host name is not resolved here; an administrator can always pick ``poll``.
    """
    app_url = get_settings().app_url
    if app_url_problem(app_url) is not None or is_blocked_literal(app_url_host(app_url or "")):
        return "poll"
    return "webhook"


def _origin(url: str) -> tuple[str, str | None, int | None]:
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port


def service_host(url: str | None) -> str | None:
    return urlsplit(url).hostname if url else None


async def check_speech_base_url(value: str, host_resolver: Resolver | None = None) -> str:
    """The service's base URL as stored, without ``/v1``; 422 on ``base_url`` for a URL or a target it may not use.

    The AI provider rules apply (http(s), a host, no user name, password,
    query or fragment), and a ``?``, ``#`` or ``@`` is refused even when empty.
    The host is resolved now and every address is checked by
    :func:`~specivo.services.speech.transport.target_problem` (``https``
    unless private; never link-local, metadata or unspecified; loopback only
    with ``SPEECH_ALLOW_LOOPBACK``). Each request checks again
    (:class:`~specivo.services.speech.transport.PinnedTransport`). A plain
    ``http`` host that does not resolve is refused; an ``https`` one is
    saved, and the capabilities check reports it unreachable.
    """
    raw = (value or "").strip()
    if any(mark in raw for mark in "?#") or "@" in urlsplit(raw).netloc:
        raise ValidationError(
            _("The base URL must not hold a user name, password, query or fragment; enter the key in its own field"),
            field="base_url",
        )
    url = check_base_url(raw)
    if url.endswith("/v1"):
        url = url.removesuffix("/v1")
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        addresses = await resolve(host, port, host_resolver or resolver)
    except OSError:
        if parts.scheme == "https":
            return url
        addresses = []
    problem = target_problem(addresses, parts.scheme, allow_loopback=loopback_allowed())
    if problem is None:
        return url
    logger.info("Speech service URL refused: %s (%s)", host, PROBLEMS[problem])
    if problem == "public_http":
        message = _("Use https:// for a speech service outside your own network; http:// is only for private hosts")
    elif problem == "no_address":
        message = _("The host of this http:// URL does not resolve")
    else:
        message = _(
            "Specivo does not connect to this address: link-local, cloud metadata, unspecified, "
            "multicast, or loopback while SPEECH_ALLOW_LOOPBACK is off"
        )
    raise ValidationError(message, field="base_url")


async def get_connection(session: AsyncSession, *, for_update: bool = False) -> SpeechConnection | None:
    stmt = select(SpeechConnection).where(SpeechConnection.id == SPEECH_CONNECTION_ID)
    if for_update:
        # The locked read must see the row as it is now, not as an earlier read of this session loaded it.
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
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


#: The service's code for a key without the scope a call needs.
INSUFFICIENT_SCOPE = "insufficient_scope"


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


async def _register_endpoint(row: SpeechConnection, api_key: str) -> _StaleEndpoint:
    """Register the receiver at the service and keep the new endpoint and secret on *row*; the endpoint, for undo."""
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
    return _StaleEndpoint(row.base_url, api_key, row.webhook_endpoint_id)


async def _register_or_poll(row: SpeechConnection, api_key: str) -> _StaleEndpoint | None:
    """:func:`_register_endpoint`, except that a key without the ``webhooks`` scope leaves the receiver unregistered.

    Webhook mode then works as polling: each job says why (``delivery_note``
    ``webhook_unavailable``); the save does not fail. Any other refusal fails it.
    """
    try:
        return await _register_endpoint(row, api_key)
    except SpeechServiceRefusedError as exc:
        service = (exc.details or {}).get("service") or {}
        if service.get("status") == 403 and service.get("code") == INSUFFICIENT_SCOPE:
            logger.info("Speech webhook not registered: the key lacks the webhooks scope; results are polled")
            return None
        raise


def _refuse_if_moved(checked: tuple[str, str | None], locked: tuple[str, str | None]) -> None:
    """409 when another save changed the URL or the key while this one checked: a check is only good for its target."""
    if checked != locked:
        raise AppError(
            code="speech_connection_changed",
            message=_("The connection was changed while it was being checked; load it and try again"),
            status_code=409,
        )


@dataclass(slots=True)
class SavedConnection:
    """A save not yet committed: the row, the endpoint it replaced and the one it registered."""

    row: SpeechConnection
    stale: _StaleEndpoint | None = None
    fresh: _StaleEndpoint | None = None

    @asynccontextmanager
    async def undone_on_error(self) -> AsyncIterator[None]:
        """On any error inside, delete the endpoint this save registered (its secret would be lost), then re-raise."""
        try:
            yield
        except BaseException:
            if self.fresh is not None:
                await _delete_endpoint(self.fresh)
                self.fresh = None
            raise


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
    ) -> SavedConnection:
        """Check and apply *patch*; finish with :meth:`commit`, which also deletes a replaced endpoint."""
        # The check runs before the row is locked: it may take a while, and nothing waits on it.
        plan = await self._plan(await get_connection(session), patch)
        if plan.api_key is not None:
            plan.check = await run_check(plan.base_url, plan.api_key)
        if plan.enabled and not plan.check.ok:
            raise _check_refused(plan.check)
        checked = (plan.base_url, plan.api_key)
        row = await get_connection(session, for_update=True)
        plan = await self._plan(row, patch, plan.check)
        _refuse_if_moved(checked, (plan.base_url, plan.api_key))
        before = _snapshot(row)
        old_key = _stored_key(row)
        if row is None:
            row = SpeechConnection(id=SPEECH_CONNECTION_ID, base_url=plan.base_url)
            session.add(row)
        saved = SavedConnection(row, stale=self._release_endpoint(row, plan, old_key))
        self._apply(row, plan, actor)
        if plan.enabled and plan.receiver_mode == "webhook" and row.webhook_endpoint_id is None and plan.api_key:
            saved.fresh = await _register_or_poll(row, plan.api_key)
        async with saved.undone_on_error():
            await session.flush()
            await self._audit_save(session, row, before, plan, actor, request)
        return saved

    async def check(self, session: AsyncSession) -> SavedConnection:
        """Ask the service for its capabilities now and keep the snapshot or the error; 409 without a key."""
        row, api_key = self._key_or_conflict(await get_connection(session))
        checked = (row.base_url, api_key)
        check = await run_check(row.base_url, api_key)
        row, api_key = self._key_or_conflict(await get_connection(session, for_update=True))
        _refuse_if_moved(checked, (row.base_url, api_key))
        _record_check(row, check)
        await session.flush()
        return SavedConnection(row)

    @staticmethod
    async def commit(session: AsyncSession, saved: SavedConnection) -> SpeechConnection:
        """Commit a save; then delete the endpoint it replaced, or, when the commit fails, the one it registered."""
        async with saved.undone_on_error():
            await session.commit()
        if saved.stale is not None:
            await _delete_endpoint(saved.stale)
        # ``updated_at`` is set by the database on update and expired by the flush: load it now, not lazily.
        await session.refresh(saved.row, attribute_names=["updated_at"])
        return saved.row

    async def reregister_webhook(
        self, session: AsyncSession, actor: User, request: Request | None = None
    ) -> SavedConnection:
        """Register a new endpoint (a new secret); :meth:`commit` deletes the old one. 409 outside ``webhook`` mode."""
        row, api_key = self._key_or_conflict(await get_connection(session, for_update=True))
        if row.receiver_mode != "webhook":
            raise AppError(
                code="speech_not_webhook_mode",
                message=_("The connection polls for results; switch it to webhook mode first"),
                status_code=409,
            )
        saved = SavedConnection(row, stale=_take_endpoint(row, api_key))
        saved.fresh = await _register_endpoint(row, api_key)
        row.updated_by_id = actor.id
        async with saved.undone_on_error():
            await session.flush()
            await self._audit_reregistered(session, row, actor, request)
        return saved

    @staticmethod
    async def _audit_reregistered(
        session: AsyncSession, row: SpeechConnection, actor: User, request: Request | None
    ) -> None:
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
    async def _plan(row: SpeechConnection | None, patch: ConnectionPatch, check: _Check | None = None) -> _Plan:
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
            check=check or _Check(),
        )

    @staticmethod
    def _release_endpoint(row: SpeechConnection, plan: _Plan, old_key: str | None) -> _StaleEndpoint | None:
        """Take the endpoint off the row when it no longer fits: poll mode, another server, another key or none.

        A new key may belong to another tenant of the service: the old endpoint
        is deleted with the old key and a new one registered with the new key.

        Removing the key drops the endpoint too (deleted at the service with
        the old key, the secret cleared): without a key Specivo could no longer
        delete it, and the receiver would keep taking its events.
        """
        if row.webhook_endpoint_id is None and row.webhook_secret_encrypted is None:
            return None
        if (
            plan.receiver_mode == "poll"
            or plan.api_key is None
            or plan.key_changed
            or _origin(row.base_url) != _origin(plan.base_url)
        ):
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
