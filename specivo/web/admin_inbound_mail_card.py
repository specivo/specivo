"""The admin dashboard's incoming mail tile: failing sources, failed and stuck messages."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services.inbound_mail import health


async def inbound_mail_card_context(db: AsyncSession) -> dict[str, Any]:
    """``inbound_mail_health``: the counts the tile shows (``ok`` when they are all 0)."""
    return {"inbound_mail_health": await health.summary(db)}
