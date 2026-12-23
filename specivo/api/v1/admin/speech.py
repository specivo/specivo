"""Admin API: the instance's connection to a Specivo Speech service.

- ``GET /admin/speech/connection/``: the connection (never the key or the
  webhook secret: ``has_api_key``, ``webhook.has_secret``), its last
  capabilities snapshot and check.
- ``PATCH /admin/speech/connection/``: save it. The service is asked for its
  capabilities with the key; switching on with a check that fails answers 422
  ``speech_check_failed`` with the service's error and saves nothing. In
  ``webhook`` mode the receiver is registered at the service once the
  connection is on.
- ``POST /admin/speech/connection/check/``: check again now (409 without a key).
- ``POST /admin/speech/connection/webhook/``: register the webhook again with a
  new secret, deleting the old endpoint (409 in ``poll`` mode).

Global administrators only: a project-limited key is refused, and so is an
administrator agent working for a person who is not one
(``on_behalf_of_not_permitted``). Saves and registrations are audited
(``speech_connection_changed``). The logic is in
``specivo.services.speech.connection``.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin import require_admin_api
from specivo.core.database import DB_SESSION
from specivo.models.user import User
from specivo.schemas.speech import SpeechConnectionOut, SpeechConnectionPatch
from specivo.services.speech.connection import ConnectionPatch, SpeechConnectionService, describe, get_connection

router = APIRouter(prefix="/admin/speech", tags=["admin"])
_service = SpeechConnectionService()

_REFUSALS: dict[int | str, dict[str, Any]] = {
    403: {"description": "Not a global administrator (or an agent whose person is not one)"},
    422: {
        "description": "Invalid field, or the service refused (speech_check_failed, speech_webhook_registration_failed)"
    },
}


@router.get("/connection/", response_model=SpeechConnectionOut, responses={403: _REFUSALS[403]})
async def read_connection(
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> SpeechConnectionOut:
    """The speech service connection; ``configured`` false before the first save."""
    return SpeechConnectionOut.model_validate(describe(await get_connection(db)))


@router.patch("/connection/", response_model=SpeechConnectionOut, responses=_REFUSALS)
async def save_connection(
    data: SpeechConnectionPatch,
    request: Request,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> SpeechConnectionOut:
    """Save the connection after checking it with the service (see the module docstring)."""
    patch = ConnectionPatch(
        base_url=data.base_url,
        api_key=data.api_key.get_secret_value() if data.api_key is not None else None,
        receiver_mode=data.receiver_mode,
        enabled=data.enabled,
    )
    row = await _service.commit(db, await _service.save(db, patch, current_user, request))
    return SpeechConnectionOut.model_validate(describe(row))


@router.post(
    "/connection/check/",
    response_model=SpeechConnectionOut,
    responses={403: _REFUSALS[403], 409: {"description": "No connection with a key saved"}},
)
async def check_connection(
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> SpeechConnectionOut:
    """Ask the service for its capabilities now; the result is in ``last_check`` (and the snapshot)."""
    row = await _service.commit(db, await _service.check(db))
    return SpeechConnectionOut.model_validate(describe(row))


@router.post(
    "/connection/webhook/",
    response_model=SpeechConnectionOut,
    responses={**_REFUSALS, 409: {"description": "No connection with a key, or the connection is in poll mode"}},
)
async def reregister_webhook(
    request: Request,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> SpeechConnectionOut:
    """Register the receiver again with a new signing secret and delete the old endpoint."""
    row = await _service.commit(db, await _service.reregister_webhook(db, current_user, request))
    return SpeechConnectionOut.model_validate(describe(row))
