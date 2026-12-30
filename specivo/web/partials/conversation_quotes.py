"""htmx partial: the Conversations block of an issue or a wiki page, the quotes of the meetings and chats linked to it.

``GET /partials/issues/{ref}/conversation-quotes/`` and
``GET /partials/projects/{key}/wiki/{slug}/conversation-quotes/`` answer the
block, loaded by the page after it is shown. The quotes are read as the REST
quote routes read them (``conversation_quotes.quotes_for_item``): only of
conversations the reader may open. When the
reader has none, the answer is empty, so the placeholder is swapped for
nothing and the page holds no Conversations block at all: no heading, no count,
no "restricted" hint. An item the reader may not see, an anonymous visitor
and a signed-out reader get the same empty answer. ``page`` past the first
answers the next quotes only (the block's "Show more quotes").
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response

from specivo.core.database import DB_SESSION
from specivo.core.exceptions import NotFoundError, PermissionDeniedError, ValidationError
from specivo.services import conversation_quotes
from specivo.services.entity_link_types import wiki_ref
from specivo.services.meeting_link_service import resolve_target
from specivo.web.conversation_quote_view import QUOTE_FULL_CHARS, quote_views
from specivo.web.deps import get_current_user_optional, get_templates
from specivo.web.pagination import Paging, fixed_page_params

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User

router = APIRouter(prefix="/partials", tags=["web-partials"], include_in_schema=False)

#: Quotes in one answer; "Show more quotes" asks for the next ones.
PAGE = 20
_PAGING = fixed_page_params(PAGE)
_HEADERS = {"Cache-Control": "private, no-store"}


def _nothing() -> Response:
    return Response(content="", media_type="text/html", headers=_HEADERS)


async def _block(request: Request, db: AsyncSession, ref: str, paging: Paging, path: str) -> Response:
    user = await get_current_user_optional(request, db)
    if not user or getattr(user, "is_anonymous", False):
        return _nothing()
    reader = cast("User", user)
    try:
        item = await resolve_target(db, reader, ref)
    except NotFoundError, PermissionDeniedError, ValidationError:
        return _nothing()
    quotes, total = await conversation_quotes.quotes_for_item(
        db, item, reader, offset=paging.offset, limit=paging.limit, max_chars=QUOTE_FULL_CHARS
    )
    if not quotes:
        return _nothing()
    # The service reads PAGE links and may drop one whose words are gone: the next page starts after all PAGE.
    more = paging.offset + paging.limit < total
    response = get_templates().TemplateResponse(
        request,
        "pages/conversations/_quotes_block.html",
        context={
            "views": quote_views(quotes),
            "total": total,
            "offset": paging.offset,
            "next_url": paging.href(path, page=paging.page + 1) if more else "",
            "block_id": "sp-conversation-quotes",
            "user": reader,
        },
    )
    response.headers.update(_HEADERS)
    return response


@router.get("/issues/{issue_ref}/conversation-quotes/", response_class=HTMLResponse)
async def issue_conversation_quotes(
    issue_ref: str, request: Request, db: AsyncSession = DB_SESSION, paging: Paging = Depends(_PAGING)
) -> Response:
    """The Conversations block of an issue; empty when the reader has no quote to see."""
    return await _block(request, db, issue_ref, paging, f"/partials/issues/{quote(issue_ref)}/conversation-quotes/")


@router.get("/projects/{project_key}/wiki/{slug}/conversation-quotes/", response_class=HTMLResponse)
async def page_conversation_quotes(
    project_key: str,
    slug: str,
    request: Request,
    db: AsyncSession = DB_SESSION,
    paging: Paging = Depends(_PAGING),
) -> Response:
    """The Conversations block of a wiki page; empty when the reader has no quote to see."""
    path = f"/partials/projects/{quote(project_key)}/wiki/{quote(slug)}/conversation-quotes/"
    return await _block(request, db, wiki_ref(project_key.upper(), slug), paging, path)
