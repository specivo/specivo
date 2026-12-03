"""Admin settings API — global application settings, the anonymous access switch, meeting media conversion."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin import require_admin_api
from specivo.core.constants import MEETING_MEDIA_CONVERSION_SETTING, MEETING_MEDIA_ORIGINAL_HOURS_SETTING
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError
from specivo.models.user import User
from specivo.schemas.anonymous_access import AnonymousAccessOut, AnonymousAccessProject, AnonymousAccessUpdate
from specivo.schemas.meeting import MeetingMediaSettingsOut, MeetingMediaSettingsUpdate
from specivo.schemas.money import ReportingCurrencyOut, ReportingCurrencyUpdate
from specivo.services.ai_subscription_service import SELF_SERVICE_SETTING_KEY as AI_SUBSCRIPTIONS_SELF_SERVICE_KEY
from specivo.services.anonymous_access_service import (
    ANONYMOUS_ACCESS_SETTING_KEY,
    is_anonymous_access_enabled,
    list_projects_with_anonymous_permissions,
    set_anonymous_access_enabled,
)
from specivo.services.currency_service import REPORTING_CURRENCY_SETTING_KEY, CurrencyService
from specivo.services.exchange_rate_service import EXCHANGE_RATE_SETTING_KEYS
from specivo.services.meeting_media_settings import conversion_state, media_settings, update_media_settings
from specivo.services.settings_service import SettingsService
from specivo.services.sso.auth_settings import AUTH_SETTING_KEYS

router = APIRouter(tags=["admin"])
_service = SettingsService()

# Settings with their own endpoint, because changing them needs confirmation
# or an audit entry the generic key/value PATCH cannot provide.
_MANAGED_SETTINGS = {
    ANONYMOUS_ACCESS_SETTING_KEY: "/api/v1/admin/settings/anonymous-access/",
    REPORTING_CURRENCY_SETTING_KEY: "/api/v1/admin/settings/reporting-currency/",
    AI_SUBSCRIPTIONS_SELF_SERVICE_KEY: "/api/v1/admin/ai-subscriptions/settings/",
    **dict.fromkeys(sorted(EXCHANGE_RATE_SETTING_KEYS), "/api/v1/admin/exchange-rates/settings/"),
    **dict.fromkeys(sorted(AUTH_SETTING_KEYS), "/api/v1/admin/settings/authentication/"),
    MEETING_MEDIA_CONVERSION_SETTING: "/api/v1/admin/settings/meeting-media/",
    MEETING_MEDIA_ORIGINAL_HOURS_SETTING: "/api/v1/admin/settings/meeting-media/",
}


@router.get("/admin/settings/")
async def get_settings(
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> dict[str, str | None]:
    """Return all application settings as a key→value dict (admin only)."""
    return await _service.get_all(db)


@router.patch("/admin/settings/")
async def update_settings(
    updates: dict[str, str | None],
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> dict[str, str | None]:
    """Upsert one or more settings (admin only).

    Keys not in the request body are left unchanged.
    Pass ``null`` as a value to clear a setting. Settings that have their own
    endpoint (the anonymous access switch, the reporting currency, the
    exchange rate settings, the ``sso.*`` authentication settings) are
    refused with 422.
    """
    for key in sorted(updates):
        if key in _MANAGED_SETTINGS:
            raise AppError(
                code="setting_managed_elsewhere",
                message=f"'{key}' can only be changed through {_MANAGED_SETTINGS[key]}",
                status_code=422,
                field=key,
            )
    result = await _service.set_many(db, updates)

    # Update in-memory brand name cache if changed
    if "brand_name" in updates:
        from specivo.web.deps import set_brand_name

        set_brand_name(updates["brand_name"] or "Specivo")

    return result


async def _anonymous_access_out(db: AsyncSession) -> AnonymousAccessOut:
    projects = await list_projects_with_anonymous_permissions(db)
    return AnonymousAccessOut(
        enabled=await is_anonymous_access_enabled(db),
        projects=[
            AnonymousAccessProject(key=p.key, name=p.name, anonymous_permissions=list(p.anonymous_permissions))
            for p in projects
        ],
    )


@router.get("/admin/settings/anonymous-access/", response_model=AnonymousAccessOut)
async def get_anonymous_access(
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> AnonymousAccessOut:
    """Return the anonymous access switch and the projects opted in to it (admin only)."""
    return await _anonymous_access_out(db)


@router.patch("/admin/settings/anonymous-access/", response_model=AnonymousAccessOut)
async def update_anonymous_access(
    data: AnonymousAccessUpdate,
    request: Request,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> AnonymousAccessOut:
    """Turn the anonymous access switch on or off (admin only).

    The switch alone exposes nothing: a public project can only be read
    without an account while the switch is on and the project is opted in.
    Turning it on requires ``confirmed_projects``, the keys listed in
    ``details.projects`` of the previous 409. Without it the response is 409
    ``confirmation_required``; if the opted-in projects changed since, it is
    409 ``confirmation_stale`` with the current list. An empty list confirms
    that nothing is opted in. Turning it off needs no confirmation. Every
    change is written to the security audit log.
    """
    await set_anonymous_access_enabled(
        db, data.enabled, current_user, confirmed_projects=data.confirmed_projects, request=request
    )
    await db.commit()
    return await _anonymous_access_out(db)


@router.get("/admin/settings/reporting-currency/", response_model=ReportingCurrencyOut)
async def get_reporting_currency(
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> ReportingCurrencyOut:
    """Return the instance reporting currency (admin only). Projects may override it."""
    return ReportingCurrencyOut(code=await CurrencyService().get_instance_reporting_currency(db))


@router.patch("/admin/settings/reporting-currency/", response_model=ReportingCurrencyOut)
async def update_reporting_currency(
    data: ReportingCurrencyUpdate,
    request: Request,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> ReportingCurrencyOut:
    """Set the instance reporting currency (admin only).

    The code must name a currency enabled on the instance (422
    ``currency_unknown`` / ``currency_inactive`` otherwise). Projects with an
    override of their own keep it. Audited.
    """
    code = await CurrencyService().set_instance_reporting_currency(db, data.code, current_user, request=request)
    return ReportingCurrencyOut(code=code)


async def _meeting_media_out(db: AsyncSession) -> MeetingMediaSettingsOut:
    settings = await media_settings(db)
    state = await conversion_state(settings)
    return MeetingMediaSettingsOut(
        conversion=settings.conversion,
        original_retention_hours=settings.original_retention_hours,
        status=state.status,
        unavailable_reason=state.unavailable_reason,
        ffmpeg_version=state.ffmpeg_version,
        reported_at=state.reported_at,
    )


_MEETING_MEDIA_RISKS = """
**Conversion** (``audio``, the default) re-encodes every meeting recording to an audio-only Opus copy with all
metadata removed, plays only that copy, and deletes the upload a set time after (``original_retention_hours``,
which projects may override; 0 deletes it at once). Video is kept only until the upload is deleted: after that,
only the audio remains. Until then, only administrators can download the upload.

**Turning it off** (``off``) plays uploads as they are. What that means:

- A crafted file can target bugs in the browser's media decoder on the computer of anyone who plays it.
- Recordings can carry personal metadata, such as a location, a device or an owner's name, and every reader can
  download it.
- The file headers Specivo sends stop a file from running as a web page on this site, but they do not protect
  the decoder.

Turning it off stops conversion and purging; copies already made keep being played, and deleted uploads do not
come back. Turning it on converts new uploads and, through an hourly sweep, the recordings that have no copy yet.
Every change is audited (``meeting_media_settings_changed``).
"""


@router.get("/admin/settings/meeting-media/", response_model=MeetingMediaSettingsOut)
async def get_meeting_media_settings(
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> MeetingMediaSettingsOut:
    """Return the meeting media conversion settings and whether conversion runs (admin only)."""
    return await _meeting_media_out(db)


@router.patch(
    "/admin/settings/meeting-media/", response_model=MeetingMediaSettingsOut, description=_MEETING_MEDIA_RISKS
)
async def update_meeting_media_settings(
    data: MeetingMediaSettingsUpdate,
    request: Request,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> MeetingMediaSettingsOut:
    """Change the meeting media conversion settings (instance administrators only, audited)."""
    await update_media_settings(
        db,
        current_user,
        conversion=data.conversion,
        original_retention_hours=data.original_retention_hours,
        request=request,
    )
    await db.commit()
    return await _meeting_media_out(db)
