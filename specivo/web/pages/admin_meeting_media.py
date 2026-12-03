"""Web admin: the meeting media conversion card on the settings page (plain form, no script).

The card shows whether conversion runs (or why it is unavailable), the
conversion setting, the default delay before uploads are deleted, and what
turning conversion off means. Saving redirects back to the card; an unusable
value changes nothing and says so. Changes are audited by the service
(``meeting_media_settings.update_media_settings``).
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.constants import (
    MEETING_MEDIA_CONVERSION_MODES,
    MEETING_MEDIA_CONVERSION_SETTING,
    MEETING_MEDIA_ORIGINAL_HOURS_MAX,
    MEETING_MEDIA_ORIGINAL_HOURS_SETTING,
)
from specivo.core.database import DB_SESSION
from specivo.models.user import User
from specivo.services.meeting_media_settings import conversion_state, media_settings, update_media_settings
from specivo.web.deps import redirect_to
from specivo.web.pages.admin import require_admin

router = APIRouter(tags=["web-admin"], include_in_schema=False)

_CARD = "/admin/settings/?media={result}#meeting-media-result"
_RESULTS = ("saved", "invalid_hours", "invalid_conversion")
#: Kept out of the generic key/value table on the page: this card (and its own API) changes them.
MEDIA_SETTING_KEYS = frozenset({MEETING_MEDIA_CONVERSION_SETTING, MEETING_MEDIA_ORIGINAL_HOURS_SETTING})


async def meeting_media_context(db: AsyncSession, result: str | None) -> dict[str, Any]:
    """The template context of the card; *result* is one of :data:`_RESULTS` after a save."""
    settings = await media_settings(db)
    return {
        "media_settings": settings,
        "media_state": await conversion_state(settings),
        "media_hours_max": MEETING_MEDIA_ORIGINAL_HOURS_MAX,
        "media_result": result if result in _RESULTS else None,
    }


def _hours(raw: str) -> int | None:
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    return value if 0 <= value <= MEETING_MEDIA_ORIGINAL_HOURS_MAX else None


@router.post("/admin/settings/meeting-media/", response_model=None)
async def admin_settings_meeting_media(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    conversion: str = Form(""),
    original_retention_hours: str = Form(""),
) -> Response:
    """Save the conversion setting and the default delay before uploads are deleted."""
    hours = _hours(original_retention_hours)
    if conversion not in MEETING_MEDIA_CONVERSION_MODES:
        return redirect_to(_CARD.format(result="invalid_conversion"), status_code=303)
    if hours is None:
        return redirect_to(_CARD.format(result="invalid_hours"), status_code=303)
    await update_media_settings(
        db,
        user,
        conversion=conversion,  # type: ignore[arg-type]
        original_retention_hours=hours,
        request=request,
    )
    await db.commit()
    return redirect_to(_CARD.format(result="saved"), status_code=303)
