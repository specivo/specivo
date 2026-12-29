"""What the frame of a page needs (the bell, the timer, the sidebar) when a ``POST`` answers with the page.

A page load gets it from ``deps.get_current_user_optional``. A form that is
refused, or that shows a secret once, answers its ``POST`` with a page too:
it calls :func:`load_for_answer` before it renders.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from specivo.web.clients_navigation import load_clients_navigation
from specivo.web.deps import load_active_timer, load_header_notifications
from specivo.web.requests_navigation import load_requests_navigation

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User


async def load_for_answer(request: Request, db: AsyncSession, user: User) -> None:
    """Load the header's and the sidebar's state, unless this request has it already."""
    await load_active_timer(request, db, user, answer=True)
    await load_header_notifications(request, db, user, answer=True)
    await load_clients_navigation(request, db, user, answer=True)
    await load_requests_navigation(request, db, user, answer=True)
