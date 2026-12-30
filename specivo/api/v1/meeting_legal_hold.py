"""Legal hold of a meeting's transcript: retention keeps it, and the meeting cannot be deleted.

``GET``, ``PUT`` and ``DELETE /projects/{key}/meetings/{number}/legal-hold/``,
with ``manage_project`` (403) for a meeting the caller may open (404), as for
a chat (``conversations.api.set_legal_hold``).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.database import DB_SESSION
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.services import agent_read_guard
from specivo.services.meeting_lookup import find_meeting
from specivo.services.permission_service import Permission

router = APIRouter(tags=["meetings"])
_HOLD = "/projects/{project_key}/meetings/{number}/legal-hold/"


class LegalHoldOut(BaseModel):
    legal_hold: bool


async def _conversation(
    db: AsyncSession, project_key: str, number: int, user: User, request: Request
) -> conversations.Conversation:
    _project, meeting = await find_meeting(db, project_key, number, user, Permission.MANAGE_PROJECT, request=request)
    return await conversations.get(db, meeting.conversation_id)


@router.get(_HOLD, response_model=LegalHoldOut)
async def get_legal_hold(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> LegalHoldOut:
    conversation = await _conversation(db, project_key, number, current_user, request)
    await agent_read_guard.require(db, current_user, Permission.MANAGE_PROJECT, conversation.project_id)
    return LegalHoldOut(legal_hold=conversation.legal_hold)


@router.put(_HOLD, response_model=LegalHoldOut)
async def set_legal_hold(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> LegalHoldOut:
    """Keep the transcript whatever the retention of meetings says; until it is cleared, the meeting stays."""
    conversation = await _conversation(db, project_key, number, current_user, request)
    held = await conversations.set_legal_hold(db, conversation, current_user, held=True)
    return LegalHoldOut(legal_hold=held.legal_hold)


@router.delete(_HOLD, response_model=LegalHoldOut)
async def clear_legal_hold(
    project_key: str,
    number: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = DB_SESSION,
) -> LegalHoldOut:
    """Let retention apply again."""
    conversation = await _conversation(db, project_key, number, current_user, request)
    held = await conversations.set_legal_hold(db, conversation, current_user, held=False)
    return LegalHoldOut(legal_hold=held.legal_hold)
