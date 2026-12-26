"""Administration → Incoming mail: the settings page, the section's tabs and the dashboard tile.

- ``GET  /admin/incoming-mail/``: the ``mail_in.*`` settings form, the example
  reply address and its length, the message log retention next to the reply
  address lifetime, and the warnings for the settings in force.
- ``POST /admin/incoming-mail/``: save every setting through
  ``settings_admin.save`` (the admin API's service: codec checks, audit). A
  refusal answers the page again (422) with each message next to its field
  and the fields as typed; a key generation that moves by more than one needs
  the confirm box.

The dashboard tile is ``specivo.web.admin_inbound_mail_card``; the sources and the message log are their own modules
(``admin_inbound_mail_sources``, ``admin_inbound_mail_messages``).
Global administrators only; saving needs a signed-in browser session, like
the API route.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.database import DB_SESSION
from specivo.core.i18n import gettext as _
from specivo.models.user import User
from specivo.services.inbound_mail import settings as mail_in
from specivo.services.inbound_mail import settings_admin
from specivo.web.deps import get_templates, redirect_to
from specivo.web.pages.admin import require_admin, require_admin_session

router = APIRouter(tags=["web-admin"], include_in_schema=False)

SECTION = "/admin/incoming-mail/"
HEADERS = {"Cache-Control": "private, no-store"}
_NOTICES = frozenset({"saved"})
#: ``<input type="datetime-local">`` value format.
_LOCAL_FORMAT = "%Y-%m-%dT%H:%M"


def zone_of(user: User) -> ZoneInfo:
    """The administrator's time zone (UTC when theirs is unknown)."""
    try:
        return ZoneInfo(user.timezone or "UTC")
    except KeyError, ValueError:
        return ZoneInfo("UTC")


def render(
    request: Request, template: str, user: User, tab: str, context: dict[str, Any], status_code: int = 200
) -> Response:
    """A page of the section, never cached (it can show a secret once)."""
    response = get_templates().TemplateResponse(
        request,
        template,
        context={"user": user, "active_page": "admin", "mail_tab": tab, **context},
        status_code=status_code,
    )
    response.headers.update(HEADERS)
    return response


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class SettingsForm:
    """The settings form as shown: the values in force, or the fields as posted."""

    enabled: bool = False
    reply_enabled: bool = False
    reply_address_template: str = ""
    reply_project_default: str = "off"
    reply_token_ttl_days: str = "90"  # noqa: S105 - a number of days, not a secret
    from_match: str = "required"
    auth_results: str = "when_present"
    authserv_ids: str = ""
    rejection_notices: str = "on"
    reply_key_generation: str = "1"
    reply_key_previous_until: str = ""
    confirm_generation_jump: bool = False
    confirm_previous_key_grace: bool = False
    errors: dict[str, str] = field(default_factory=dict)


def form_of(values: mail_in.MailInSettings, zone: ZoneInfo) -> SettingsForm:
    """The form filled with the settings in force (the previous generation's end in the reader's zone)."""
    until = values.reply_key_previous_until
    return SettingsForm(
        enabled=values.enabled,
        reply_enabled=values.reply_enabled,
        reply_address_template=values.reply_address_template,
        reply_project_default=values.reply_project_default,
        reply_token_ttl_days=str(values.reply_token_ttl_days),
        from_match=values.from_match,
        auth_results=values.auth_results,
        authserv_ids=", ".join(values.authserv_ids),
        rejection_notices=values.rejection_notices,
        reply_key_generation=str(values.reply_key_generation),
        reply_key_previous_until=until.astimezone(zone).strftime(_LOCAL_FORMAT) if until else "",
    )


def _whole(text: str) -> int | None:
    stripped = text.strip()
    if not stripped or len(stripped) > 10 or not stripped.lstrip("-").isdigit():
        return None
    return int(stripped)


def _local_time(text: str, zone: ZoneInfo) -> datetime | None:
    """A ``datetime-local`` value read in *zone*; ``ValueError`` for one that is not a date and time."""
    if not text.strip():
        return None
    return datetime.strptime(text.strip(), _LOCAL_FORMAT).replace(tzinfo=zone)


def posted_form(data: Any) -> SettingsForm:
    """The fields of a posted settings form, as typed."""

    def text(name: str, limit: int = 400) -> str:
        return str(data.get(name) or "")[:limit]

    return SettingsForm(
        enabled=data.get("enabled") == "1",
        reply_enabled=data.get("reply_enabled") == "1",
        reply_address_template=text("reply_address_template"),
        reply_project_default=text("reply_project_default", 20),
        reply_token_ttl_days=text("reply_token_ttl_days", 20),
        from_match=text("from_match", 20),
        auth_results=text("auth_results", 20),
        authserv_ids=text("authserv_ids", 4000),
        rejection_notices=text("rejection_notices", 20),
        reply_key_generation=text("reply_key_generation", 20),
        reply_key_previous_until=text("reply_key_previous_until", 40),
        confirm_generation_jump=data.get("confirm_generation_jump") == "1",
        confirm_previous_key_grace=data.get("confirm_previous_key_grace") == "1",
    )


def change_of(form: SettingsForm, zone: ZoneInfo) -> settings_admin.SettingsChange:
    """The service's view of the form; text that is no number becomes -1, which the service refuses."""
    ttl = _whole(form.reply_token_ttl_days)
    generation = _whole(form.reply_key_generation)
    try:
        until = _local_time(form.reply_key_previous_until, zone)
    except ValueError:
        form.errors["reply_key_previous_until"] = _("Enter a date and time")
        until = None
    return settings_admin.SettingsChange(
        enabled=form.enabled,
        reply_enabled=form.reply_enabled,
        reply_address_template=form.reply_address_template.strip(),
        reply_project_default=form.reply_project_default,
        reply_token_ttl_days=-1 if ttl is None else ttl,
        from_match=form.from_match,
        auth_results=form.auth_results,
        authserv_ids=tuple(item.strip() for item in form.authserv_ids.split(",") if item.strip()),
        rejection_notices=form.rejection_notices,
        reply_key_generation=-1 if generation is None else generation,
        reply_key_previous_until=until,
        confirm_generation_jump=form.confirm_generation_jump,
        confirm_previous_key_grace=form.confirm_previous_key_grace,
    )


async def _settings_page(
    request: Request,
    db: AsyncSession,
    user: User,
    *,
    form: SettingsForm | None = None,
    notice: str = "",
    status_code: int = 200,
) -> Response:
    values = await mail_in.load_mail_in_settings(db)
    shown = form or form_of(values, zone_of(user))
    example = settings_admin.example_address(shown.reply_address_template.strip())
    context = {
        "form": shown,
        "stored_generation": values.reply_key_generation,
        "example_address": example,
        "example_length": len(example) if example else None,
        "log_retention_days": get_settings().mail_in_log_retention_days,
        "ttl_max_days": mail_in.TOKEN_TTL_MAX_DAYS,
        "generation_max": mail_in.KEY_GENERATION_MAX,
        "warnings": settings_admin.warnings_for(values),
        "notice": notice if notice in _NOTICES else "",
        "zone_name": zone_of(user).key,
    }
    return render(request, "pages/admin/inbound_mail_settings.html", user, "settings", context, status_code)


@router.get(SECTION, response_class=HTMLResponse)
async def inbound_mail_settings_page(
    request: Request,
    user: Annotated[User, Depends(require_admin)],
    db: AsyncSession = DB_SESSION,
    notice: str = Query("", max_length=20),
) -> Response:
    """The incoming mail settings, with the warnings for the values in force."""
    return await _settings_page(request, db, user, notice=notice)


@router.post(SECTION, response_model=None)
async def inbound_mail_settings_save(
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Save every setting at once; the page with a message next to each refused field."""
    form = posted_form(await request.form())
    change = change_of(form, zone_of(user))
    if form.errors:
        return await _settings_page(request, db, user, form=form, status_code=422)
    result = await settings_admin.save(db, change, actor=user, request=request)
    if result.errors:
        form.errors.update(result.errors)
        return await _settings_page(request, db, user, form=form, status_code=422)
    await db.commit()
    return redirect_to(SECTION + "?notice=saved", 303)


# ---------------------------------------------------------------------------
# A person's reply addresses (Administration → Users → a person)
# ---------------------------------------------------------------------------


@router.post("/admin/users/{user_id}/mail-reply/revoke/", response_model=None)
async def revoke_user_reply_addresses(
    user_id: int,
    request: Request,
    user: Annotated[User, Depends(require_admin_session)],
    db: AsyncSession = DB_SESSION,
) -> Response:
    """Stop every reply address sent to the person so far (signed-in administrator); audited."""
    from specivo.services.mail_reply_revocation import revoke_mail_reply_addresses
    from specivo.web.pages.admin import _person_target_or_404, _user_page_redirect

    target = await _person_target_or_404(db, user_id)
    await revoke_mail_reply_addresses(db, target, user, request)
    await db.commit()
    return _user_page_redirect(user_id, "reply_revoked")
