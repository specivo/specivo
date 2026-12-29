"""Chat history API: older messages of a chat, from the export file of its app.

- ``POST /projects/{key}/conversations/chat/{n}/history/preview/`` reads a
  file and says what importing it would do. Nothing is stored.
- ``POST .../history/`` imports it: 200 when it is done, 202 when a job goes
  on with it. ``GET .../chat/{n}/`` then shows how far it is
  (``history_import``).

The body is the file itself (``application/json``), as Telegram Desktop
writes it: ``result.json`` of one supergroup or channel, at most 50 MB. Both
need ``manage_conversations`` (403); a chat the caller may not open is 404.
These checks come before the body is read, and again after it. A process
holds one large file at a time (503 ``history_busy``).

The file is other people's messages: it is held in memory, never written to
the disk here, and kept in the database only while the job needs it. Answers
are kept by no cache.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.ingest_common import read_body
from specivo.conversations import api as conversations
from specivo.conversations.schemas.history_import import HistoryImportOut, HistoryPreviewOut
from specivo.core.constants import CHAT_EXPORT_MAX_BYTES, TRANSCRIPT_BODY_READ_SECONDS, TRANSCRIPT_LARGE_PARSE_BYTES
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError
from specivo.core.i18n import gettext as _
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.services import chat_history_import, request_credentials
from specivo.services.conversation_lookup import find_chat
from specivo.services.permission_service import Permission

router = APIRouter(tags=["conversations"])

_HISTORY = "/projects/{project_key}/conversations/chat/{number}/history"
_BODY: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "description": "result.json as Telegram Desktop exports one supergroup or channel",
        "content": {"application/json": {"schema": {"type": "object"}}},
    }
}
_RESPONSES: dict[int | str, dict[str, Any]] = {
    408: {"description": "request_timeout: the file took over two minutes to arrive"},
    409: {
        "description": (
            "conversation_paused, conversation_archived, source_paused, history_import_running or erasure_running"
        )
    },
    413: {"description": "file_too_large: over 50 MB"},
    415: {"description": "unsupported_media_type: send the file as application/json"},
    422: {
        "description": (
            "history_import_unsupported: not a chat of a Telegram bot; notice_required; "
            "history_file_invalid (import only): see details"
        )
    },
    503: {"description": "history_busy or transcript_busy: another large file is being read, with Retry-After"},
}


class _Large:
    """Whether this process holds a large file now."""

    held = False


@asynccontextmanager
async def _room_for(request: Request) -> AsyncIterator[None]:
    """Room for the body in memory: 503 for a second large one, or one that does not say its size."""
    declared = request.headers.get("content-length", "")
    if declared.isdecimal() and int(declared) <= TRANSCRIPT_LARGE_PARSE_BYTES:
        yield
        return
    if _Large.held:
        raise AppError(
            code="history_busy",
            message=_("Another large file is being read; try again in a moment."),
            status_code=503,
            headers={"Retry-After": "30"},
        )
    _Large.held = True
    try:
        yield
    finally:
        _Large.held = False


async def _read(request: Request) -> bytes:
    media = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if media != "application/json":
        raise AppError(
            code="unsupported_media_type",
            message=_("Send the exported file itself as application/json."),
            status_code=415,
        )
    try:
        async with asyncio.timeout(TRANSCRIPT_BODY_READ_SECONDS):
            return await read_body(request, CHAT_EXPORT_MAX_BYTES)
    except TimeoutError:
        raise AppError(
            code="request_timeout", message=_("The upload took too long; try again."), status_code=408
        ) from None
    except AppError as exc:
        if exc.status_code != status.HTTP_413_CONTENT_TOO_LARGE:
            raise
        raise AppError(code="file_too_large", message=_("The file is larger than 50 MB."), status_code=413) from None


async def _open(
    db: AsyncSession, project_key: str, number: int, user: User, request: Request
) -> conversations.Conversation:
    _project, chat = await find_chat(db, project_key, number, user, Permission.MANAGE_CONVERSATIONS, request=request)
    await conversations.history_import.require_ready(db, chat, user)
    return chat


async def _file(db: AsyncSession, request: Request) -> conversations.history_import.HistoryFile:
    since = datetime.now(UTC)
    await conversations.release_connection(db)  # no pooled connection is held while the body arrives
    return await conversations.history_import.read(await _read(request), since)


@router.post(f"{_HISTORY}/preview/", response_model=HistoryPreviewOut, openapi_extra=_BODY, responses=_RESPONSES)
async def preview_history(
    project_key: str,
    number: int,
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> HistoryPreviewOut:
    """What importing the file would do: who wrote, the range, the first messages, what is stored already.

    A file that cannot be imported is ``ok: false`` with the reason and its place.
    """
    response.headers["Cache-Control"] = "private, no-store"
    await _open(db, project_key, number, current_user, request)
    async with _room_for(request):
        file = await _file(db, request)
        await request_credentials.recheck_caller(db, current_user, request, hold=False)
        chat = await _open(db, project_key, number, current_user, request)
        return await conversations.history_import.preview(db, chat, file)


@router.post(
    f"{_HISTORY}/",
    response_model=HistoryImportOut,
    openapi_extra=_BODY,
    responses={**_RESPONSES, 202: {"model": HistoryImportOut, "description": "A job imports the file"}},
)
async def import_history(
    project_key: str,
    number: int,
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> HistoryImportOut:
    """Store the messages of the file that the chat does not have yet; sending the same file again is safe.

    What was written before the recording notice, is too old to be kept, or
    comes from somebody who is not recorded stays out, and nothing stored is
    changed. The messages open no requests and notify nobody.
    """
    response.headers["Cache-Control"] = "private, no-store"
    await _open(db, project_key, number, current_user, request)
    async with _room_for(request):
        file = await _file(db, request)
        await request_credentials.recheck_caller(db, current_user, request)
        chat = await _open(db, project_key, number, current_user, request)
        row = await chat_history_import.start(db, chat, file, current_user)
    if row.finished_at is None:
        response.status_code = status.HTTP_202_ACCEPTED
    return HistoryImportOut.model_validate(row)
