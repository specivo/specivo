"""The "My client requests" entry of the sidebar, for whoever may see chats in some project.

As ``web/clients_navigation.py``: worked out once per full page load, and it decides nothing about access.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from specivo.services.project_navigation import links_to_own_requests
from specivo.web.deps import renders_full_page

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

REQUESTS_NAVIGATION_STATE_KEY = "requests_navigation"


async def load_requests_navigation(request: Request, db: AsyncSession, user: Any, *, answer: bool = False) -> None:
    """Leave on the request whether the sidebar links the reader's requests. *answer*: a ``POST`` that shows a page."""
    if not (answer or renders_full_page(request)) or hasattr(request.state, REQUESTS_NAVIGATION_STATE_KEY):
        return
    setattr(request.state, REQUESTS_NAVIGATION_STATE_KEY, await links_to_own_requests(db, user))


def requests_navigation_context(request: Request) -> dict[str, object]:
    """Template context processor: ``requests_navigation`` for the sidebar."""
    return {"requests_navigation": getattr(request.state, REQUESTS_NAVIGATION_STATE_KEY, False)}
