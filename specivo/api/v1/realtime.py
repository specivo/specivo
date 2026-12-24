"""Realtime ticket endpoint: ``POST /api/v1/realtime/ticket/``.

A signed-in browser asks for a single-use ticket here and sends it as the
first message on the WebSocket (``{STEALTH_PREFIX}/ws/``); see
:mod:`specivo.realtime.router` and :mod:`specivo.realtime.tickets`.

Browser sessions only: a request authenticated with an API key gets 403
``realtime_browser_only`` (agents use REST, MCP and outgoing webhooks). The
ticket is bound to the request's login session, so signing out or revoking
the session closes the socket. 404 when ``REALTIME_ENABLED`` is false;
``REALTIME_TICKET_RATE_LIMIT_PER_MINUTE`` tickets per user and minute.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.access_tokens import request_session
from specivo.core.config import get_settings
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError, NotFoundError
from specivo.core.rate_limit import enforce_rate_limit
from specivo.core.security import get_current_user
from specivo.models.user import User
from specivo.realtime.tickets import TICKET_TTL_SECONDS, TicketUnavailable, issue_ticket
from specivo.schemas.realtime import RealtimeTicketOut

router = APIRouter(tags=["realtime"])


async def _require_realtime_enabled() -> None:
    if not get_settings().realtime_enabled:
        raise NotFoundError()


@router.post(
    "/realtime/ticket/",
    response_model=RealtimeTicketOut,
    dependencies=[Depends(_require_realtime_enabled)],
)
async def create_realtime_ticket(
    request: Request,
    response: Response,
    current_user: Annotated[User, Depends(get_current_user)],
    db: AsyncSession = DB_SESSION,
) -> RealtimeTicketOut:
    """Issue a single-use WebSocket ticket for the current browser session (valid 30 seconds)."""
    if getattr(request.state, "api_key_id", None) is not None:
        raise AppError(
            code="realtime_browser_only",
            message="Live updates are for browser sessions; API keys use the REST API, MCP and webhooks",
            status_code=403,
        )
    await enforce_rate_limit(
        request,
        response,
        "realtime_ticket",
        get_settings().realtime_ticket_rate_limit_per_minute,
        60,
        identifier=str(current_user.id),
    )
    found = await request_session(request, db)
    if found is None or found[0] != current_user.id:
        raise AppError(
            code="realtime_session_required",
            message="A signed-in session is required for live updates",
            status_code=401,
        )
    try:
        ticket = await issue_ticket(current_user.id, str(found[1]))
    except TicketUnavailable:
        raise AppError(  # noqa: B904
            code="realtime_unavailable",
            message="Live updates are temporarily unavailable",
            status_code=503,
        )
    return RealtimeTicketOut(ticket=ticket, expires_in=TICKET_TTL_SECONDS)
