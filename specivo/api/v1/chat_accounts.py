"""A user's own chat accounts: the code that links one, the linked ones, and removing a link.

A linked account is the user's in every chat of its source: they are named
there, count as staff in their projects, and are a member of the chats they
write in. Making a code and removing a link need the person signed in (403
``api_key_not_allowed`` for any API key).
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Response, status

from specivo.conversations import api as conversations
from specivo.conversations.schemas.chat_people import ChatAccountOut, LinkCodeOut
from specivo.core.database import DbSession
from specivo.core.rate_limit import rate_limit
from specivo.core.security import get_current_user
from specivo.models.user import User

router = APIRouter(prefix="/users/me/chat-accounts", tags=["users"])

CurrentUser = Annotated[User, Depends(get_current_user)]


@router.get("/", response_model=list[ChatAccountOut])
async def list_chat_accounts(db: DbSession, current_user: CurrentUser) -> list[ChatAccountOut]:
    """The chat accounts linked to the caller, oldest link first."""
    return await conversations.chat_accounts.list_own(db, current_user)


@router.post("/", response_model=LinkCodeOut, status_code=status.HTTP_201_CREATED)
async def create_link_code(
    db: DbSession,
    current_user: CurrentUser,
    response: Response,
    _rl: None = Depends(rate_limit("chat_account_code", max_requests=10, window_seconds=60)),
) -> LinkCodeOut:
    """A code that links one chat account to the caller: send it to the bot from that account within 30 minutes.

    It replaces the code made before, and is shown this once.
    """
    response.headers["Cache-Control"] = "private, no-store"
    return await conversations.create_link_code(db, current_user)


@router.delete("/{account_id}/", status_code=status.HTTP_204_NO_CONTENT)
async def unlink_chat_account(
    account_id: Annotated[int, Path(gt=0, le=9_223_372_036_854_775_807)], db: DbSession, current_user: CurrentUser
) -> Response:
    """Remove the link, and with it the memberships it gave; messages already mapped to the caller stay so."""
    await conversations.chat_accounts.unlink_own(db, account_id, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
