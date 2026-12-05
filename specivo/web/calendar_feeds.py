"""The public feed URL: ``GET {STEALTH_PREFIX}/calendar/feeds/{token}.ics``.

No sign-in: the token is the credential. Everything the answer depends on is
decided in :func:`specivo.services.calendar_feed_delivery.deliver`; this
route copies it out. Nothing here logs the URL. An unexpected error answers a
plain 500 and is logged with the token's prefix only, never through the
application's error page (which could echo the path).
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import Response

from specivo.core.client_ip import get_client_ip
from specivo.core.database import DbSession
from specivo.models.calendar_feed import TOKEN_PREFIX_LENGTH
from specivo.services.calendar_feed_delivery import deliver

logger = logging.getLogger(__name__)

router = APIRouter(include_in_schema=False)


@router.get("/calendar/feeds/{token}.ics")
async def calendar_feed(token: str, request: Request, db: DbSession) -> Response:
    """The feed of *token* as ``text/calendar``; one 404 for every token that leads nowhere."""
    try:
        answer = await deliver(db, token, request.headers.get("if-none-match"), client=get_client_ip(request))
    except Exception:
        logger.exception("Calendar feed %s...: the feed could not be built", token[:TOKEN_PREFIX_LENGTH])
        await db.rollback()
        return Response(
            b"Internal Server Error",
            status_code=500,
            headers={"Cache-Control": "no-store", "Content-Type": "text/plain; charset=utf-8"},
        )
    return Response(answer.body, status_code=answer.status, headers=answer.headers)
