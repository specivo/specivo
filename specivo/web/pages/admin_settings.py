"""Instance settings and their web forms."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Form, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.database import DB_SESSION
from specivo.models.user import User
from specivo.services.cross_project_suggestions import SETTING, set_instance_opt_in
from specivo.services.settings_service import SettingsService
from specivo.web.deps import get_templates, redirect_to
from specivo.web.pages.admin import require_admin, require_admin_session

router = APIRouter(tags=["web-admin"], include_in_schema=False)
_settings_svc = SettingsService()


@router.get("/admin/settings/", response_class=HTMLResponse)
async def admin_settings(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Render the settings management page."""
    from zoneinfo import available_timezones

    from specivo.core.locales import LANGUAGE_LABELS, get_available_locales

    settings = await _settings_svc.get_all(db)
    available = get_available_locales()
    language_choices = [(code, LANGUAGE_LABELS.get(code, code)) for code in available]
    current_default = settings.get("default_language") or get_settings().default_language
    if current_default not in available:
        current_default = "en"

    timezone_choices = sorted(available_timezones())
    current_default_timezone = settings.get("default_timezone") or "UTC"

    # Search indexing (FTS): seed the card minimally; the Alpine component
    # fetches fresh state (running job, last result, reindex_needed) on init.
    from specivo.core.config import _ALLOWED_FTS_LANGUAGES
    from specivo.tasks.search import reindex_needed_key

    fts_language = settings.get("search_fts_language") or get_settings().search_fts_language
    fts_reindex_needed = settings.get(reindex_needed_key(None)) == "1"

    # Anonymous access has its own card with a confirmation step, so it is
    # kept out of the generic key/value table (whose API refuses the key).
    from specivo.services.anonymous_access_service import (
        ANONYMOUS_ACCESS_SETTING_KEY,
        is_anonymous_access_enabled,
        list_projects_with_anonymous_permissions,
    )

    anonymous_access_enabled = await is_anonymous_access_enabled(db)
    # Calendar feeds have their own card too: the switch is audited (``set_feeds_enabled``).
    from specivo.services.calendar_feed_service import ENABLED_SETTING_KEY as CALENDAR_FEEDS_SETTING_KEY
    from specivo.services.calendar_feed_service import feeds_enabled

    calendar_feeds_enabled = await feeds_enabled(db)
    anonymous_access_projects = await list_projects_with_anonymous_permissions(db)
    from specivo.services.search_engine_service import (
        SEARCH_ENGINE_INDEXING_SETTING_KEY,
        is_indexing_enabled,
    )

    search_engine_indexing = await is_indexing_enabled(db)
    from specivo.services.external_images import SETTING_KEY as EXTERNAL_IMAGES_SETTING_KEY
    from specivo.services.external_images import read_policy as read_external_images_policy

    external_images = await read_external_images_policy(db)
    # The similar-issues switch is a checkbox in the Defaults card.
    from specivo.services.similar_issues import SIMILAR_ISSUES_SETTING_KEY, instance_setting_enabled

    similar_issues_enabled = instance_setting_enabled(settings.get(SIMILAR_ISSUES_SETTING_KEY))
    # The sso.* authentication settings have their own card (and API) too, and
    # the reporting currency is set on the currencies page.
    from specivo.services.currency_service import REPORTING_CURRENCY_SETTING_KEY
    from specivo.services.exchange_rate_service import EXCHANGE_RATE_SETTING_KEYS
    from specivo.services.sso.auth_settings import AUTH_SETTING_KEYS, get_auth_settings
    from specivo.services.sso.provider_service import ProviderService

    hidden_keys = (
        AUTH_SETTING_KEYS
        | EXCHANGE_RATE_SETTING_KEYS
        | {
            ANONYMOUS_ACCESS_SETTING_KEY,
            CALENDAR_FEEDS_SETTING_KEY,
            EXTERNAL_IMAGES_SETTING_KEY,
            SEARCH_ENGINE_INDEXING_SETTING_KEY,
            SIMILAR_ISSUES_SETTING_KEY,
            SETTING,
            REPORTING_CURRENCY_SETTING_KEY,
        }
    )
    generic_settings = {k: v for k, v in settings.items() if k not in hidden_keys}
    auth_settings = await get_auth_settings(db)
    sso_providers, _ = await ProviderService().list_providers(db)

    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/admin/settings.html",
        context={
            "user": user,
            "active_page": "admin",
            "settings": generic_settings,
            "anonymous_access_enabled": anonymous_access_enabled,
            "anonymous_access_projects": anonymous_access_projects,
            "calendar_feeds_enabled": calendar_feeds_enabled,
            "external_images": external_images,
            "search_engine_indexing": search_engine_indexing,
            "language_choices": language_choices,
            "current_default_language": current_default,
            "timezone_choices": timezone_choices,
            "current_default_timezone": current_default_timezone,
            "fts_language": fts_language,
            "fts_allowed": sorted(_ALLOWED_FTS_LANGUAGES),
            "fts_reindex_needed": fts_reindex_needed,
            "similar_issues_enabled": similar_issues_enabled,
            "similar_links_cross_project": settings.get(SETTING) == "true",
            "auth_settings": auth_settings,
            "sso_providers": [
                {"slug": p.slug, "display_name": p.display_name, "enabled": p.enabled} for p in sso_providers
            ],
            "sso_force_local_login": get_settings().sso_force_local_login,
        },
    )


@router.post("/admin/settings/defaults/", response_model=None)
async def admin_settings_defaults(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    default_language: str = Form(""),
    default_timezone: str = Form(""),
    fts_language: str = Form(""),
    similar_issues_enabled: str = Form(""),
) -> Response:
    """Persist the workspace defaults (UI language, timezone, FTS analyzer
    language, similar-issue suggestions) in a single save.

    Each field is validated independently — language against the installed
    locales, timezone against the IANA database, FTS language against the
    allowed regconfig list. Unknown values are ignored (left unchanged) while
    valid values are saved. The runtime language override is refreshed whenever
    the UI language is updated, and changing the FTS analyzer language flags a
    reindex as needed.
    """
    from zoneinfo import available_timezones

    from specivo.core.config import _ALLOWED_FTS_LANGUAGES
    from specivo.core.locales import get_available_locales
    from specivo.core.runtime_settings import set_default_language_override
    from specivo.services.chat_request_reminders import after_timezone_change
    from specivo.tasks.search import reindex_needed_key

    to_set: dict[str, str | None] = {}
    code = default_language.strip()
    if code and code in get_available_locales():
        to_set["default_language"] = code
    tz = default_timezone.strip()
    if tz and tz in available_timezones():
        to_set["default_timezone"] = tz
    fts = fts_language.strip()
    if fts and fts in _ALLOWED_FTS_LANGUAGES:
        current_fts = (await _settings_svc.get(db, "search_fts_language")) or get_settings().search_fts_language
        to_set["search_fts_language"] = fts
        if fts != current_fts:
            to_set[reindex_needed_key(None)] = "1"

    # The checkbox follows a hidden "false" input of the same name, so a ticked
    # box arrives as "true" (the last value wins) and an unticked one as "false".
    # Any other value, or none, leaves the switch unchanged.
    if similar_issues_enabled in ("true", "false"):
        from specivo.services.similar_issues import SIMILAR_ISSUES_SETTING_KEY

        to_set[SIMILAR_ISSUES_SETTING_KEY] = similar_issues_enabled

    if to_set:
        old_timezone = await _settings_svc.get(db, "default_timezone")
        await _settings_svc.set_many(db, to_set)
        if to_set.get("default_timezone", old_timezone) != old_timezone:
            await after_timezone_change(db)
        await db.commit()
        if "default_language" in to_set:
            set_default_language_override(to_set["default_language"])

    return redirect_to("/admin/settings/", status_code=303)


@router.post("/admin/settings/cross-project-suggestions/", response_model=None)
async def cross_project_suggestions(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    enabled: Literal["true", "false"] = Form(...),
) -> Response:
    await set_instance_opt_in(db, enabled == "true", user, request)
    await db.commit()
    return redirect_to("/admin/settings/", status_code=303)


@router.post("/admin/settings/calendar-feeds/", response_model=None)
async def admin_settings_calendar_feeds(
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
    enabled: Literal["true", "false"] = Form(...),
) -> Response:
    """Turn calendar feeds on or off for the instance; audited (``set_feeds_enabled``)."""
    from specivo.services.calendar_feed_service import set_feeds_enabled

    await set_feeds_enabled(db, enabled == "true", user, request=request)
    await db.commit()
    return redirect_to("/admin/settings/#calendar-feeds", status_code=303)


@router.post("/admin/settings/search-engines/", response_model=None)
async def admin_settings_search_engines(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    search_engine_indexing: str = Form(""),
) -> Response:
    """Turn search engine indexing of the anonymously readable pages on or off.

    The checkbox follows a hidden "false" input of the same name, so a ticked
    box arrives as "true" and an unticked one as "false". Any other value
    changes nothing.
    """
    from specivo.services.search_engine_service import SEARCH_ENGINE_INDEXING_SETTING_KEY

    if search_engine_indexing in ("true", "false"):
        await _settings_svc.set_many(db, {SEARCH_ENGINE_INDEXING_SETTING_KEY: search_engine_indexing})
        await db.commit()
    return redirect_to("/admin/settings/", status_code=303)


def _render_anonymous_access_confirm(
    request: Request,
    user: User,
    projects: list,
    *,
    stale: bool = False,
    status_code: int = 200,
) -> Response:
    templates = get_templates()
    return templates.TemplateResponse(
        request,
        "pages/admin/anonymous_access_confirm.html",
        context={"user": user, "active_page": "admin", "projects": projects, "stale": stale},
        status_code=status_code,
    )


@router.post("/admin/settings/anonymous-access/", response_model=None)
async def admin_settings_anonymous_access(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    enabled: str = Form(""),
    confirm: str = Form(""),
    confirmed_projects: list[str] = Form(default=[]),
) -> Response:
    """Turn the anonymous access switch on or off.

    ``enabled=1`` without ``confirm=1`` changes nothing and redirects to the
    confirmation page. That page posts ``confirm=1`` with the keys it showed as
    ``confirmed_projects``; if the opted-in projects changed in the meantime,
    it is rendered again with the current list and a notice (409). Turning the
    switch off needs no confirmation.
    """
    from specivo.services.anonymous_access_service import (
        AnonymousAccessConfirmationRequiredError,
        AnonymousAccessConfirmationStaleError,
        set_anonymous_access_enabled,
    )

    try:
        await set_anonymous_access_enabled(
            db,
            enabled == "1",
            user,
            confirmed_projects=confirmed_projects if confirm == "1" else None,
            request=request,
        )
    except AnonymousAccessConfirmationRequiredError:
        return redirect_to("/admin/settings/anonymous-access/confirm/", status_code=303)
    except AnonymousAccessConfirmationStaleError as exc:
        return _render_anonymous_access_confirm(request, user, exc.projects, stale=True, status_code=409)
    await db.commit()
    return redirect_to("/admin/settings/", status_code=303)


@router.get("/admin/settings/anonymous-access/confirm/", response_class=HTMLResponse)
async def admin_settings_anonymous_access_confirm(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Ask the administrator to confirm turning anonymous access on, naming the opted-in projects."""
    from specivo.services.anonymous_access_service import (
        is_anonymous_access_enabled,
        list_projects_with_anonymous_permissions,
    )

    if await is_anonymous_access_enabled(db):
        return redirect_to("/admin/settings/", status_code=303)
    return _render_anonymous_access_confirm(request, user, await list_projects_with_anonymous_permissions(db))


# ---------------------------------------------------------------------------
# Email
