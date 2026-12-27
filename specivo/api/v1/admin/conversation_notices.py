"""Admin API: the notice that tells a chat it is recorded.

- ``GET  /admin/conversations/notice-texts/``: every version, by language.
- ``POST /admin/conversations/notice-texts/``: a new version, active at once
  (200 with the active one when the text is the same).
- ``GET  /admin/conversations/notice-settings/`` and ``PUT``: the organisation
  and the contact the texts name.

Global administrators only, also with an API key. Audited
(``conversation_notice_changed``).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status

from specivo.api.v1.admin import require_admin_api
from specivo.conversations import api as conversations
from specivo.conversations.schemas.notice import (
    NoticeLanguage,
    NoticeSettings,
    NoticeSettingsOut,
    NoticeTextCreate,
    NoticeTextOut,
)
from specivo.core.constants import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT
from specivo.core.database import DbSession
from specivo.models.user import User
from specivo.schemas.common import PaginatedResponse
from specivo.services import conversation_notice

router = APIRouter(prefix="/admin/conversations", tags=["admin"])

Admin = Annotated[User, Depends(require_admin_api)]


@router.get("/notice-texts/", response_model=PaginatedResponse[NoticeTextOut])
async def list_notice_texts(
    db: DbSession,
    admin: Admin,
    language: Annotated[NoticeLanguage | None, Query()] = None,
    active: bool | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(DEFAULT_PAGE_LIMIT, ge=1, le=MAX_PAGE_LIMIT),
) -> PaginatedResponse[NoticeTextOut]:
    """The notice texts, by language, the newest version first."""
    items, total = await conversations.notice_texts.list_texts(db, admin, language, active, offset, limit)
    return PaginatedResponse[NoticeTextOut](total_count=total, offset=offset, limit=limit, items=items)


@router.post("/notice-texts/", response_model=NoticeTextOut, status_code=status.HTTP_201_CREATED)
async def create_notice_text(data: NoticeTextCreate, response: Response, db: DbSession, admin: Admin) -> NoticeTextOut:
    """Publish a text: the chats told in this language are out of date until their bots post it."""
    row, created = await conversations.notice_texts.publish(db, data, admin)
    if not created:
        response.status_code = status.HTTP_200_OK
    return (await conversations.notice_texts.to_out(db, [row], admin))[0]


@router.get("/notice-settings/", response_model=NoticeSettingsOut)
async def get_notice_settings(db: DbSession, admin: Admin) -> NoticeSettingsOut:
    return NoticeSettingsOut(**await conversation_notice.read_details(db))


@router.put("/notice-settings/", response_model=NoticeSettingsOut)
async def update_notice_settings(data: NoticeSettings, db: DbSession, admin: Admin) -> NoticeSettingsOut:
    """Say who records and whom to ask; the texts that name a changed one get a new version."""
    return await conversation_notice.save_details(db, data, admin)
