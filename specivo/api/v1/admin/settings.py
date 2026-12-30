"""Admin settings API — global application settings, the anonymous access and calendar feeds switches."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.api.v1.admin import require_admin_api
from specivo.core.database import DB_SESSION
from specivo.core.exceptions import AppError
from specivo.models.user import User
from specivo.schemas.anonymous_access import AnonymousAccessOut, AnonymousAccessProject, AnonymousAccessUpdate
from specivo.schemas.calendar_feed import CalendarFeedsSwitch
from specivo.schemas.external_images import ExternalImagesSettings
from specivo.schemas.money import ReportingCurrencyOut, ReportingCurrencyUpdate
from specivo.services.ai_billing_account_service import EMPLOYER_TAX_DEFAULT_KEY
from specivo.services.ai_subscription_service import SELF_SERVICE_SETTING_KEY as AI_SUBSCRIPTIONS_SELF_SERVICE_KEY
from specivo.services.anonymous_access_service import (
    ANONYMOUS_ACCESS_SETTING_KEY,
    is_anonymous_access_enabled,
    list_projects_with_anonymous_permissions,
    set_anonymous_access_enabled,
)
from specivo.services.calendar_feed_service import ENABLED_SETTING_KEY as CALENDAR_FEEDS_SETTING_KEY
from specivo.services.calendar_feed_service import feeds_enabled, set_feeds_enabled
from specivo.services.conversation_notice import SETTING_KEYS as NOTICE_SETTING_KEYS
from specivo.services.cross_project_suggestions import SETTING as CROSS_PROJECT_SUGGESTIONS
from specivo.services.cross_project_suggestions import instance_enabled, set_instance_opt_in
from specivo.services.currency_service import REPORTING_CURRENCY_SETTING_KEY, CurrencyService
from specivo.services.exchange_rate_service import EXCHANGE_RATE_SETTING_KEYS
from specivo.services.external_images import SETTING_KEY as EXTERNAL_IMAGES_SETTING_KEY
from specivo.services.external_images import keep_policy, policy_from_input, read_policy, set_policy
from specivo.services.inbound_mail.settings import MAIL_IN_SETTING_KEYS
from specivo.services.settings_service import SettingsService
from specivo.services.sso.auth_settings import AUTH_SETTING_KEYS

router = APIRouter(tags=["admin"])
_service = SettingsService()

# Settings with their own endpoint, because changing them needs confirmation
# or an audit entry the generic key/value PATCH cannot provide.
_MANAGED_SETTINGS = {
    ANONYMOUS_ACCESS_SETTING_KEY: "/api/v1/admin/settings/anonymous-access/",
    CALENDAR_FEEDS_SETTING_KEY: "/api/v1/admin/settings/calendar-feeds/",
    CROSS_PROJECT_SUGGESTIONS: "/api/v1/admin/settings/cross-project-suggestions/",
    EXTERNAL_IMAGES_SETTING_KEY: "/api/v1/admin/settings/external-images/",
    REPORTING_CURRENCY_SETTING_KEY: "/api/v1/admin/settings/reporting-currency/",
    AI_SUBSCRIPTIONS_SELF_SERVICE_KEY: "/api/v1/admin/ai-subscriptions/settings/",
    EMPLOYER_TAX_DEFAULT_KEY: "/api/v1/admin/ai-billing-accounts/tax-default/",
    **dict.fromkeys(sorted(EXCHANGE_RATE_SETTING_KEYS), "/api/v1/admin/exchange-rates/settings/"),
    **dict.fromkeys(sorted(NOTICE_SETTING_KEYS.values()), "/api/v1/admin/conversations/notice-settings/"),
    **dict.fromkeys(sorted(AUTH_SETTING_KEYS), "/api/v1/admin/settings/authentication/"),
    **dict.fromkeys(sorted(MAIL_IN_SETTING_KEYS), "/api/v1/admin/inbound-mail/settings/"),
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
    endpoint (the anonymous access and calendar feeds switches, the reporting currency, the
    exchange rate settings, the recording notice's organisation and contact, the ``sso.*`` authentication settings, the
    ``mail_in.*`` incoming mail settings) are refused with 422.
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
    change is written to the security audit log. Turning it on needs a
    session: an API key gets 403 ``api_key_not_allowed``.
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


class CrossProjectSuggestionsSetting(BaseModel):
    enabled: bool


@router.get("/admin/settings/cross-project-suggestions/")
async def get_cross_project_suggestions(
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> CrossProjectSuggestionsSetting:
    return CrossProjectSuggestionsSetting(enabled=bool(await db.scalar(select(instance_enabled()))))


@router.patch("/admin/settings/cross-project-suggestions/")
async def update_cross_project_suggestions(
    data: CrossProjectSuggestionsSetting,
    request: Request,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> CrossProjectSuggestionsSetting:
    await set_instance_opt_in(db, data.enabled, current_user, request)
    await db.commit()
    return data


@router.get("/admin/settings/calendar-feeds/", response_model=CalendarFeedsSwitch)
async def get_calendar_feeds_switch(
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> CalendarFeedsSwitch:
    """Whether calendar feeds are on for the instance (admin only). On unless turned off."""
    return CalendarFeedsSwitch(enabled=await feeds_enabled(db))


@router.patch(
    "/admin/settings/calendar-feeds/",
    response_model=CalendarFeedsSwitch,
    responses={403: {"description": "Not an administrator, or turning feeds on with an API key or a login token"}},
)
async def update_calendar_feeds_switch(
    data: CalendarFeedsSwitch,
    request: Request,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> CalendarFeedsSwitch:
    """Turn calendar feeds on or off for the whole instance (admin only).

    Off, every feed URL answers 404 and nobody can create or rotate a feed;
    on again, the existing URLs work again. Every change is written to the
    security audit log (``calendar_feeds_switch_changed``). Turning feeds on
    needs a browser session: an API key or a login token gets 403
    ``api_key_not_allowed``; turning them off works with a key too, for
    incident automation.
    """
    enabled = await set_feeds_enabled(db, data.enabled, current_user, request=request)
    await db.commit()
    return CalendarFeedsSwitch(enabled=enabled)


@router.get("/admin/settings/external-images/", response_model=ExternalImagesSettings)
async def get_external_images(
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> ExternalImagesSettings:
    """What happens to images from other sites in rendered Markdown (admin only)."""
    policy = await read_policy(db)
    return ExternalImagesSettings(mode=policy.mode, sites=[site.source for site in policy.sites])


@router.put(
    "/admin/settings/external-images/",
    response_model=ExternalImagesSettings,
    responses={
        403: {"description": "Not an administrator, or allowing more sites with an API key or a login token"},
        422: {"description": "A site that cannot go on the allowlist, or allowlist mode with no site"},
    },
)
async def update_external_images(
    data: ExternalImagesSettings,
    request: Request,
    current_user: User = Depends(require_admin_api),
    db: AsyncSession = DB_SESSION,
) -> ExternalImagesSettings:
    """Block images from other sites, allow them from the listed sites, or copy them (admin only).

    Sites are normalised (lower case, default port dropped, duplicates
    removed). Every change is written to the security audit log
    (``external_images_policy_changed``). Allowing images from more sites (turning the
    allowlist or copying on, or adding a site, also to the list kept while blocked) needs
    a browser session: an API key or a
    login token gets 403 ``api_key_not_allowed``. Blocking, or removing sites,
    works with a key too, for incident automation.
    """
    policy, parsed = policy_from_input(data.mode.value, "\n".join(data.sites))
    if policy is None:
        raise AppError(
            code="invalid_external_images_policy", message=" ".join(parsed.errors), status_code=422, field="sites"
        )
    saved = await set_policy(db, policy.mode, policy.sites, current_user, request=request)
    await db.commit()
    keep_policy(saved)
    return ExternalImagesSettings(mode=saved.mode, sites=[site.source for site in saved.sites])
