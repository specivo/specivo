"""Admin API: erase a person's data from chats, meetings and the issues their words were copied into.

``POST /admin/conversations/erasure-requests/`` stores a request and shows
what it would change; ``POST .../{id}/confirm/`` starts it with a typed
phrase; ``GET .../{id}/`` is its report. Only for a global administrator
signed in with a browser: every API key and login token gets 403, an
administrator's own too. What is erased cannot be restored.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, status

from specivo.api.v1.admin import require_admin_session_api
from specivo.core.database import DbSession
from specivo.models.user import User
from specivo.schemas.conversation_erasure import (
    ErasureConfirmIn,
    ErasurePreviewOut,
    ErasureReportOut,
    ErasureRequestCreate,
)
from specivo.services import conversation_erasure

router = APIRouter(prefix="/admin/conversations/erasure-requests", tags=["admin"])

AdminInBrowser = Annotated[User, Depends(require_admin_session_api)]
RequestId = Annotated[int, Path(gt=0, le=9_223_372_036_854_775_807)]


@router.post("/", response_model=ErasurePreviewOut, status_code=status.HTTP_201_CREATED)
async def create_erasure_request(
    data: ErasureRequestCreate, db: DbSession, admin: AdminInBrowser, request: Request
) -> ErasurePreviewOut:
    """Whom the request means and what it would change. Nothing is erased before it is confirmed."""
    return await conversation_erasure.preview(db, data, admin, request)


@router.post("/{request_id}/confirm/", response_model=ErasureReportOut, status_code=status.HTTP_202_ACCEPTED)
async def confirm_erasure_request(
    request_id: RequestId, data: ErasureConfirmIn, db: DbSession, admin: AdminInBrowser, request: Request
) -> ErasureReportOut:
    """Start the erasure; it runs in the background and cannot be undone.

    409 `conversation_on_hold` while a legal hold keeps any of the conversations: then nothing is erased.
    409 `preview_changed` when the preview named by `fingerprint` is not what would be erased now: look at the
    new one in `details.preview` and send its fingerprint.
    """
    return await conversation_erasure.confirm(db, request_id, data, admin, request)


@router.get("/{request_id}/", response_model=ErasureReportOut)
async def get_erasure_request(request_id: RequestId, db: DbSession, _admin: AdminInBrowser) -> ErasureReportOut:
    """How far the erasure is, by conversation, and what is left to look at; no names and no text."""
    return await conversation_erasure.report(db, request_id)
