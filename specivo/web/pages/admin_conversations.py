"""Administration → Conversations: the section's address, its tabs and who gets in.

Sources, the recording notice, retention and storage, and erasure requests
are modules of their own (``admin_conversations_*``). Global administrators
signed in with a browser only, for reading too: the pages name people who are
not users, and conversations on legal hold. Neither an API key nor a login
token sent by a script opens them.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from specivo.core.database import DbSession
from specivo.models.user import User
from specivo.web.deps import redirect_to
from specivo.web.page_answers import PageRequest
from specivo.web.pages.admin import require_admin_session

router = APIRouter(tags=["web-admin"], include_in_schema=False)

SECTION = "/admin/conversations/"


def _page(request: Request, db: DbSession, user: Annotated[User, Depends(require_admin_session)]) -> PageRequest:
    return PageRequest(request, db, user)


#: An administrator signed in with a browser.
AdminPage = Annotated[PageRequest, Depends(_page)]


async def render(
    page: PageRequest, template: str, tab: str, context: dict[str, Any], status_code: int = 200
) -> Response:
    """A page of the section; *template* is its name in ``pages/admin/``."""
    shared = {"active_page": "admin", "conversations_tab": tab, "section": SECTION}
    return await page.render(f"pages/admin/{template}", {**shared, **context}, status_code)


@router.get(SECTION, response_model=None)
async def conversations_home(_page: AdminPage) -> Response:
    """The section opens on its sources."""
    return redirect_to(SECTION + "sources/")
