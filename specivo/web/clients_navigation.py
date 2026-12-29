"""The "Clients" entry of the sidebar: worked out once per full page load, for whoever may open the clients pages.

As ``web/project_navigation.py``: it links, and decides nothing about access.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from specivo.services import client_access
from specivo.web.deps import renders_full_page

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

CLIENTS_NAVIGATION_STATE_KEY = "clients_navigation"


async def load_clients_navigation(request: Request, db: AsyncSession, user: Any, *, answer: bool = False) -> None:
    """Leave on the request whether the sidebar links the clients pages. *answer*: a ``POST`` answered with a page."""
    if not (answer or renders_full_page(request)) or hasattr(request.state, CLIENTS_NAVIGATION_STATE_KEY):
        return
    setattr(request.state, CLIENTS_NAVIGATION_STATE_KEY, await client_access.links_to_clients(db, user))


def clients_navigation_context(request: Request) -> dict[str, object]:
    """Template context processor: ``clients_navigation`` for the sidebar."""
    return {"clients_navigation": getattr(request.state, CLIENTS_NAVIGATION_STATE_KEY, False)}
