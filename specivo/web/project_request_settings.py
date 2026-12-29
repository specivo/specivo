"""Project settings → Client requests: what the tab shows. Saved with ``PATCH /api/v1/projects/{key}/``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from specivo.services.conversation_request_settings import (
    MAX_GAP_HOURS,
    MIN_GAP_HOURS,
    in_effect,
    instance_timezone,
    working_hours,
)
from specivo.services.permission_service import is_module_enabled
from specivo.web.meeting_pages_base import TIMEZONES

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.project import Project


async def request_settings_context(db: AsyncSession, project: Project) -> dict[str, Any]:
    """``request_settings``: the settings in effect; None while the project has no chats."""
    if not await is_module_enabled(db, project.id, "conversations"):
        return {"request_settings": None}
    hours = working_hours(project.settings).model_dump(mode="json")
    if hours["end"] == "24:00":  # a time field has no 24:00: midnight as the end of the day is written 00:00
        hours["end"] = "00:00"
    return {
        "request_settings": {
            "values": in_effect(project.settings) | {"working_hours": hours},
            "instance_timezone": await instance_timezone(db),
            "timezones": TIMEZONES,
            "min_gap": MIN_GAP_HOURS,
            "max_gap": MAX_GAP_HOURS,
        }
    }
