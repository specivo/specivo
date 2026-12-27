"""Incoming forge webhooks: ``POST /hooks/{provider}/{public_id}/``.

One URL per repository integration. In order:

1. A body over ``GIT_HOOK_MAX_BODY_BYTES`` is refused with 413, by its
   ``Content-Length`` and again while reading.
2. An unknown provider, an unknown or malformed id and a disabled integration
   all answer the same 404.
3. Rate limits: per integration, and per client address for ids that match
   nothing. 429.
4. The signature or token is checked on the raw bytes, before any parsing.
   401, logged with the integration id and client address only. A request
   signed with the integration's replay key instead of its secret counts only
   as a new issue, and is cut down to that
   (``specivo.services.issue_mirror.replay``); any other is a 401 too.
5. The delivery is recorded once (``ON CONFLICT DO NOTHING``); a delivery id
   seen before answers 200 ``duplicate`` and changes nothing.
6. A payload that names another repository (by the forge's repository id
   once one is known, else by name) is ``ignored``; ``ping`` is answered at
   once; an event Specivo uses (push, pull/merge request, review, CI,
   deployment, tag, release, issue: ``ForgeProvider.event_kind``) is
   committed as ``accepted``, queued for the Celery task, and answered 202,
   so a large push never makes the forge wait.

Events Specivo does not use, once their signature is verified, are answered
200 ``ignored`` and logged in the delivery log **without their payload**,
and do not count against the integration's rate limit: "send everything" on
the forge is safe. Confidential items (GitLab confidential issues and notes,
anything flagged ``confidential``) are never stored, whatever the event.

An ``issues`` event is stored only while the integration mirrors issues and
the action is one the mirror handles (``specivo.services.issue_mirror.intake``),
and only then spends a rate limit: a new issue the integration's, a change to
an issue one of its own of the same size, so outsiders' edits and labels never
crowd out pushes or new issues. The forge's repository id (from a verified
``ping`` or ``issues`` delivery) and whether the repository is private (any
verified delivery) go into the integration's ``last_delivery_at`` update.

The route is exempt from CSRF (``_CSRF_EXEMPT_PATTERNS``): forges call it
server to server and the signature is the proof.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import secret_box
from specivo.core.client_ip import get_client_ip, rate_limit_subject
from specivo.core.config import get_settings
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError
from specivo.core.rate_limit import enforce_rate_limit
from specivo.hooks.development import MIRROR_KINDS
from specivo.hooks.providers import PROVIDER_NAMES, ForgeProvider, SignatureError, get_provider
from specivo.hooks.providers.base import is_confidential, repository_id, repository_private, repository_updated_at
from specivo.models.repository import (
    DELIVERY_ACCEPTED,
    DELIVERY_DUPLICATE,
    DELIVERY_FAILED,
    DELIVERY_IGNORED,
    DELIVERY_PROCESSED,
    RepositoryIntegration,
)
from specivo.services.issue_mirror.intake import BUDGET_DELIVERIES, BUDGET_REPLAY, classify_mirror_event, mirror_budget
from specivo.services.issue_mirror.replay import replay_key, replayed_payload
from specivo.services.repository_delivery_intake import (
    RepositoryFacts,
    decode_payload,
    find_integration,
    other_repository,
    queue_processing,
    record_delivery,
)
from specivo.services.repository_service import REPO_INTEGRATION_SECRET_PURPOSE

logger = logging.getLogger(__name__)

hooks_router = APIRouter(prefix="/hooks", tags=["hooks"])


def _not_found() -> AppError:
    # Identical for every reason, so the answer does not say which ids exist.
    return AppError(code="not_found", message="Not found", status_code=404)


def _too_large() -> AppError:
    return AppError(code="payload_too_large", message="Payload too large", status_code=413)


async def _read_body(request: Request, limit: int) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                raise _too_large()
        except ValueError:
            raise AppError(code="bad_request", message="Invalid Content-Length", status_code=400) from None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise _too_large()
        chunks.append(chunk)
    return b"".join(chunks)


async def _lookup(db: AsyncSession, provider_name: str, public_id: str) -> RepositoryIntegration | None:
    if provider_name not in PROVIDER_NAMES:
        return None
    try:
        parsed = uuid.UUID(public_id)
    except ValueError:
        return None
    return await find_integration(db, provider_name, parsed)


def _verify(
    provider: ForgeProvider, integration: RepositoryIntegration, request: Request, body: bytes
) -> dict[str, Any] | None:
    """Refuse a request that is not signed; the payload that counts when the replay key signed it, else None."""
    client = get_client_ip(request) or "unknown"
    try:
        secret = secret_box.decrypt(integration.secret_encrypted, REPO_INTEGRATION_SECRET_PURPOSE)
    except secret_box.SecretUnreadableError:
        logger.warning(
            "Repository hook secret unreadable (SECRET_KEY changed?): integration %d; rotate the secret",
            integration.id,
            extra={"integration_id": integration.id, "client_ip": client, "outcome": "unauthorized"},
        )
        raise AppError(code="webhook_unauthorized", message="Invalid signature", status_code=401) from None
    try:
        provider.verify(request.headers, body, secret)
        return None
    except SignatureError as exc:
        replayed = _replayed(provider, integration, request, body)
        if replayed is not None:
            return replayed
        logger.warning(
            "Repository hook signature refused: integration %d from %s (%s)",
            integration.id,
            client,
            exc,
            extra={"integration_id": integration.id, "client_ip": client, "outcome": "unauthorized"},
        )
        raise AppError(code="webhook_unauthorized", message="Invalid signature", status_code=401) from None


def _replayed(
    provider: ForgeProvider, integration: RepositoryIntegration, request: Request, body: bytes
) -> dict[str, Any] | None:
    """The new issue in a request signed with the replay key; None for any other request."""
    key = replay_key(integration)
    if key is None:
        return None
    try:
        provider.verify(request.headers, body, key)
    except SignatureError:
        return None
    return replayed_payload(provider, provider.event_type(request.headers) or "", decode_payload(body))


def _is_used(provider: ForgeProvider, event: str) -> bool:
    return event == "ping" or provider.event_kind(event) is not None


@dataclass(frozen=True, slots=True)
class _Verdict:
    """How a new delivery is recorded: status, why, whether its payload may be stored, and its repository."""

    status: str
    detail: str | None
    keep_payload: bool
    reason: str | None = None
    #: The payload names the connected repository: its id and privacy may be taken.
    same_repository: bool = False


def _classify(provider: ForgeProvider, integration: RepositoryIntegration, event: str, payload: Any) -> _Verdict:
    """How a new delivery is recorded (:class:`_Verdict`)."""
    if is_confidential(event, payload):
        return _Verdict(DELIVERY_IGNORED, f"Event {event} is about a confidential item; nothing was stored.", False)
    if not _is_used(provider, event):
        return _Verdict(DELIVERY_IGNORED, f"Event {event} is not used by Specivo; the payload was not stored.", False)
    if not isinstance(payload, dict):
        return _Verdict(DELIVERY_FAILED, "The body is not a JSON object.", False)
    kind = provider.event_kind(event)
    issue_event = kind in MIRROR_KINDS
    mismatch = other_repository(provider, integration, payload)
    if mismatch is not None:
        # Someone else's issue text is never kept.
        return _Verdict(DELIVERY_IGNORED, mismatch, not issue_event)
    if event == "ping":
        return _Verdict(DELIVERY_PROCESSED, "Ping received.", True, same_repository=True)
    if issue_event:
        status, detail, reason = classify_mirror_event(kind, provider, integration, payload)
        return _Verdict(status, detail, status == DELIVERY_ACCEPTED, reason, same_repository=True)
    return _Verdict(DELIVERY_ACCEPTED, None, True, same_repository=True)


def _repository_facts(
    event: str, provider: ForgeProvider, integration: RepositoryIntegration, verdict: _Verdict, payload: Any
) -> RepositoryFacts | None:
    """What to store about the repository with the delivery; None when it is about another one."""
    if not verdict.same_repository:
        return None
    takes_id = event == "ping" or provider.event_kind(event) in MIRROR_KINDS
    same_name = (provider.repo_full_name(payload) or "").lower() == integration.current_repo_name.lower()
    return RepositoryFacts(
        external_id=repository_id(payload) if takes_id else None,
        private=repository_private(payload),
        named_at=repository_updated_at(payload) if same_name else None,
    )


async def _spend_integration_budget(
    request: Request, response: Response, integration: RepositoryIntegration, bucket: str = BUDGET_DELIVERIES
) -> None:
    settings = get_settings()
    await enforce_rate_limit(
        request, response, bucket, settings.git_hook_rate_limit_per_minute, 60, identifier=str(integration.id)
    )


async def _spend_sender_budget(request: Request, response: Response) -> None:
    """For a request that reaches no integration, or is not signed for it: the client address pays."""
    await enforce_rate_limit(
        request,
        response,
        "git_hook_unknown",
        get_settings().git_hook_unknown_rate_limit_per_minute,
        60,
        identifier=rate_limit_subject(get_client_ip(request) or "unknown"),
    )


async def _spend_delivery_budget(
    request: Request,
    response: Response,
    integration: RepositoryIntegration,
    kind: str | None,
    payload: dict[str, Any],
    *,
    replayed: bool,
) -> None:
    """The budget of a stored issue event: replayed ones and changes have their own."""
    await _spend_integration_budget(
        request, response, integration, BUDGET_REPLAY if replayed else mirror_budget(kind, payload)
    )


@hooks_router.post("/{provider_name}/{public_id}/")
async def receive_repository_webhook(
    provider_name: str,
    public_id: str,
    request: Request,
    response: Response,
    db: AsyncSession = DB_SESSION,
) -> JSONResponse:
    """Receive a webhook from GitHub, GitLab, Gitea or Forgejo for one repository integration."""
    body = await _read_body(request, get_settings().git_hook_max_body_bytes)

    integration = await _lookup(db, provider_name, public_id)
    if integration is None:
        await _spend_sender_budget(request, response)
        raise _not_found()
    provider = get_provider(provider_name)
    try:
        replayed = _verify(provider, integration, request, body)
    except AppError:
        # Bad signatures spend the sender's IP bucket, not the integration's,
        # so someone who learned the URL cannot starve the real forge.
        await _spend_sender_budget(request, response)
        raise
    event = provider.event_type(request.headers) or "unknown"
    kind = provider.event_kind(event)
    issue_event = kind in MIRROR_KINDS
    if _is_used(provider, event) and not issue_event:
        # Verified events Specivo does not use are cheap (no payload, no task)
        # and do not spend the integration's budget.
        await _spend_integration_budget(request, response, integration)
    delivery_id = provider.delivery_id(request.headers, body)
    payload: Any = decode_payload(body) if replayed is None else replayed
    verdict = _classify(provider, integration, event, payload)
    status, detail = verdict.status, verdict.detail
    if issue_event and status == DELIVERY_ACCEPTED:
        # Issue events spend a budget only when they are stored, and changes one of their own.
        await _spend_delivery_budget(request, response, integration, kind, payload, replayed=replayed is not None)
    integration_id = integration.id
    facts = _repository_facts(event, provider, integration, verdict, payload) if replayed is None else None

    row_id = await record_delivery(
        db,
        integration,
        delivery_id=delivery_id,
        event=event,
        status=status,
        payload=payload if verdict.keep_payload and isinstance(payload, dict) else None,
        detail=detail,
        reason=verdict.reason,
        repository=facts,
    )
    log_extra = {"integration_id": integration_id, "delivery_id": delivery_id, "event": event}
    if row_id is None:
        logger.info(
            "Repository hook duplicate delivery %s", delivery_id, extra={**log_extra, "outcome": DELIVERY_DUPLICATE}
        )
        return JSONResponse({"status": DELIVERY_DUPLICATE}, status_code=200)
    await db.commit()
    logger.info("Repository hook delivery %s %s", delivery_id, status, extra={**log_extra, "outcome": status})

    if status == DELIVERY_FAILED:
        return JSONResponse({"status": status, "detail": detail}, status_code=400)
    if status == DELIVERY_ACCEPTED:
        queue_processing([row_id])
        return JSONResponse({"status": status}, status_code=202)
    return JSONResponse({"status": status}, status_code=200)
