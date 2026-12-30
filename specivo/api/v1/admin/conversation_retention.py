"""Admin API: how long conversations are kept, and what the next run deletes.

``GET /admin/conversations/retention/``, for global administrators only, also
with an API key. It changes nothing: the instance's months are environment
settings, a project's days are set on the project and a chat's on the chat.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from specivo.api.v1.admin import require_admin_api
from specivo.core.database import DbSession
from specivo.models.user import User
from specivo.schemas.conversation_retention import RetentionPreview
from specivo.services import conversation_retention

router = APIRouter(prefix="/admin/conversations", tags=["admin"])


@router.get("/retention/", response_model=RetentionPreview)
async def get_retention(db: DbSession, _admin: Annotated[User, Depends(require_admin_api)]) -> RetentionPreview:
    """The settings, when the next run is, and what it deletes if nothing changes until then; no titles or text."""
    return await conversation_retention.preview(db)
