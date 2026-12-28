"""The profile's "Linked chat accounts": the accounts of the signed-in user, the code that links one, unlinking.

Making a code answers with the code itself, shown this once: a fragment for
HTMX, the whole profile page without a script. Which bots exist is not told
by name: the user may work in none of their projects.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.core.app_url import prefixed
from specivo.core.database import DbSession
from specivo.core.i18n import gettext as _
from specivo.core.rate_limit import rate_limit
from specivo.models.user import User
from specivo.web.conversation_pages_base import HEADERS
from specivo.web.deps import get_templates, redirect_to, require_user

router = APIRouter(tags=["web-auth"], include_in_schema=False)

_MAX_BIGINT = 9_223_372_036_854_775_807

SignedIn = Annotated[User, Depends(require_user)]


async def profile_chat_accounts(db: AsyncSession, user: User, outcome: str = "") -> dict[str, Any]:
    """Template context of the section; it is left out where no chat can be linked and none is."""
    if user.is_service_account:
        return {"chat_accounts_shown": False}
    accounts = await conversations.chat_accounts.list_own(db, user)
    shown = bool(accounts) or bool(await conversations.chat_facts.active_sources(db))
    return {
        "chat_accounts_shown": shown,
        "chat_accounts": accounts,
        "chat_accounts_message": _("The chat account is no longer linked.") if outcome == "unlinked" else "",
    }


@router.post("/my/chat-accounts/", response_model=None)
async def create_link_code(
    request: Request,
    user: SignedIn,
    db: DbSession,
    _rl: None = Depends(rate_limit("chat_account_code", max_requests=10, window_seconds=60)),
) -> Response:
    """Make a link code, in place of the one before, and show it."""
    code = await conversations.create_link_code(db, user)
    await db.commit()
    if request.headers.get("HX-Request") == "true":
        return get_templates().TemplateResponse(
            request, "pages/auth/_chat_account_code.html", context={"user": user, "link_code": code}, headers=HEADERS
        )
    from specivo.web.pages.auth import render_profile

    answer = await render_profile(request, db, user, link_code=code)
    answer.headers.update(HEADERS)
    return answer


@router.post("/my/chat-accounts/{account_id}/unlink/", response_model=None)
async def unlink_account(
    account_id: Annotated[int, Path(gt=0, le=_MAX_BIGINT)], user: SignedIn, db: DbSession
) -> Response:
    """Remove one of the user's own links; 404 for any other."""
    await conversations.chat_accounts.unlink_own(db, account_id, user)
    await db.commit()
    return redirect_to(prefixed("/my/profile/?chat=unlinked#sp-chat-accounts"), status_code=303)
