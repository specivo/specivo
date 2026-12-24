"""The admin dashboard's Media metadata card: what the media worker found, rejections, and "probe again"."""

from __future__ import annotations

from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import MAX_DB_INT
from specivo.core.utils import utcnow
from specivo.services.media_tools_status import media_tools_status
from specivo.services.meeting_media_probe import recent_rejections, rejection_alarm
from specivo.services.meeting_media_reprobe import count_bulk


def _count_param(request: Request, name: str) -> int | None:
    """A non-negative count from the query string, or None when it is missing or not one."""
    raw = request.query_params.get(name, "")
    if not (raw.isascii() and raw.isdigit()) or len(raw) > len(str(MAX_DB_INT)):
        return None
    return int(raw)


async def media_card_context(db: AsyncSession, request: Request) -> dict[str, Any]:
    """What the dashboard's Media metadata card shows, with the result of a "probe again" just done."""
    rejections = await recent_rejections(db, utcnow())
    return {
        "media_tools": await media_tools_status(),
        "media_rejections": rejections,
        "media_rejection_alarm": rejection_alarm(rejections),
        "media_reprobe_count": await count_bulk(db),
        "media_reprobed": _count_param(request, "reprobed"),
        "media_reprobe_queued": _count_param(request, "queued"),
    }
