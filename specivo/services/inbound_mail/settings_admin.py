"""Changing the ``mail_in.*`` instance settings: validation, warnings and the audited save.

The typed accessor (:mod:`specivo.services.inbound_mail.settings`) reads the
values and falls back to a default for anything invalid; this module is the
only writer, and refuses what the accessor would silently replace, with an
error per field. On top of the accessor's rules it checks what the reply token
codec cannot know:

- the reply address template has exactly one ``{token}`` in its local part
  (``mail_reply_token.validate_template``), and no reply address it can
  render is ``SMTP_FROM`` or a user's address, nor is the address left
  without the token (``reply@`` for ``reply+{token}@``) a user's address:
  replies would land in a person's mailbox;
- the token lifetime is a whole number of days from 0 (never expires) to
  :data:`~specivo.services.inbound_mail.settings.TOKEN_TTL_MAX_DAYS`, and not
  longer than ``MAIL_IN_LOG_RETENTION_DAYS``: the log row is the replay record
  of a reply (a lifetime of 0 is allowed, reply tombstones then keep the
  record);
- the previous key generation's end is a date and time with a time zone,
  and setting it requires explicit confirmation;
- the key generation moves by one at a time unless the caller confirms a jump
  (a jump leaves older reply addresses no grace window).

Saving writes only the keys that changed and one ``mail_in_settings_changed``
audit event with their old and new values. Nothing is cached: the next
message reads the new values.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parseaddr
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import mail_reply_token
from specivo.core.config import get_settings
from specivo.core.i18n import gettext as _
from specivo.core.i18n import ngettext
from specivo.models.user import User
from specivo.services.inbound_mail import settings as mail_in
from specivo.services.inbound_mail import tombstones
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService
from specivo.services.settings_service import SettingsService

if TYPE_CHECKING:
    from fastapi import Request

#: An example token, to show the address a template renders and its length.
EXAMPLE_TOKEN = "a" * 45
#: Characters that join the token to the rest of a local part (``reply+{token}``).
_JOINERS = "+-._="
_TOKEN_PATTERN = "[a-z2-7]{45}"  # noqa: S105 - the shape of a token, not one
_LOCAL_HOSTS = re.compile(r"^(localhost|127\.|0\.0\.0\.0|\[::1\]|::1)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class SettingsChange:
    """The settings as an administrator submits them (every key, as typed values)."""

    enabled: bool
    reply_enabled: bool
    reply_address_template: str
    reply_project_default: str
    reply_token_ttl_days: int
    from_match: str
    auth_results: str
    authserv_ids: tuple[str, ...]
    rejection_notices: str
    reply_key_generation: int
    reply_key_previous_until: datetime | None
    #: Confirms a key generation that moves by more than one.
    confirm_generation_jump: bool = False
    #: Explicitly applies the submitted deadline to the selected generation's predecessor.
    confirm_previous_key_grace: bool = False


@dataclass(slots=True)
class SettingsCheck:
    """Refusals per field, and warnings that do not stop a save."""

    errors: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def example_address(template: str) -> str | None:
    """The reply address *template* renders for an example token, or None when it is not valid."""
    if not mail_reply_token.validate_template(template):
        return None
    return template.replace("{token}", EXAMPLE_TOKEN)


def _template_pattern(template: str) -> re.Pattern[str]:
    local, _at, domain = template.lower().rpartition("@")
    before, _tok, after = local.partition("{token}")
    return re.compile(f"{re.escape(before)}{_TOKEN_PATTERN}{re.escape(after)}@{re.escape(domain)}")


#: A token-shaped run in a local part, with the letters and digits glued to it (a template changed since,
#: ``reply{token}@`` say, may have rendered it): fails closed, no boundary needed.
_LOOSE_TOKEN = re.compile(r"[a-z0-9]*[a-z2-7]{45,}[a-z0-9]*", re.IGNORECASE)
REDACTED = "***"


def redact_address(address: str, template: str) -> str:
    """*address* with a reply token in it replaced by ``***`` (``reply+***@example.com``).

    A reply address is a credential for as long as it is valid: the log shows
    where mail went, never the token. An address the *template* renders loses
    its token whatever its shape around it; any other address loses every run
    of 45 or more token characters in its local part, with the letters and
    digits around it.
    """
    local, at, domain = address.rpartition("@")
    if not at:
        return _LOOSE_TOKEN.sub(REDACTED, address)
    if mail_reply_token.validate_template(template):
        t_local, _at, _domain = template.lower().rpartition("@")
        before, _tok, after = t_local.partition("{token}")
        if _template_pattern(template).fullmatch(address.lower()):
            return f"{local[: len(before)]}{REDACTED}{local[len(local) - len(after) :]}@{domain}"
    return _LOOSE_TOKEN.sub(REDACTED, f"{local}@{domain}")


def redact_text(text: str | None) -> str | None:
    """*text* (an error line, say) with every token-shaped run replaced by ``***``."""
    return None if text is None else _LOOSE_TOKEN.sub(REDACTED, text)


def _base_address(template: str) -> str:
    """*template* without the token and the character joining it: where plus-addressed mail lands."""
    local, _at, domain = template.lower().rpartition("@")
    before, _tok, after = local.partition("{token}")
    base = (before.rstrip(_JOINERS) + after.lstrip(_JOINERS)) or before + after
    return f"{base}@{domain}"


async def _person_addresses(session: AsyncSession, domain: str) -> list[str]:
    stmt = select(func.lower(User.email)).where(func.lower(User.email).like(f"%@{domain}"))
    return [str(email) for email in (await session.execute(stmt)).scalars().all() if email]


async def _template_error(session: AsyncSession, template: str) -> str | None:
    if not template:
        return None
    if not mail_reply_token.validate_template(template):
        return _("Use one address with {token} once in the part before the @, for example reply+{token}@example.com")
    pattern = _template_pattern(template)
    base = _base_address(template)
    smtp_from = parseaddr(get_settings().smtp_from)[1].strip().lower()
    # Plus-addressing into the sending mailbox would deliver every reply (a credential) and every bounce there.
    if smtp_from and (smtp_from == base or pattern.fullmatch(smtp_from)):
        return _("A reply address must not be the address notifications are sent from (SMTP_FROM)")
    domain = template.lower().rpartition("@")[2]
    for email in await _person_addresses(session, domain):
        if email == base or pattern.fullmatch(email):
            return _("A reply address must not be a person's address: replies would go to their mailbox")
    return None


def _ttl_error(days: int) -> str | None:
    if type(days) is not int or not 0 <= days <= mail_in.TOKEN_TTL_MAX_DAYS:
        return _("Enter a whole number of days from 0 to %(max)d") % {"max": mail_in.TOKEN_TTL_MAX_DAYS}
    retention = get_settings().mail_in_log_retention_days
    # A token works to the end of its issue day plus the lifetime: the log must outlast that.
    if days + tombstones.TOKEN_MARGIN_DAYS > retention:
        return ngettext(
            "A reply address cannot stay valid longer than the message log is kept "
            "(MAIL_IN_LOG_RETENTION_DAYS, %(days)d day): the log is what stops a reply being posted twice",
            "A reply address cannot stay valid longer than the message log is kept "
            "(MAIL_IN_LOG_RETENTION_DAYS, %(days)d days): the log is what stops a reply being posted twice",
            retention,
        ) % {"days": retention}
    return None


def _authserv_error(ids: tuple[str, ...]) -> str | None:
    if len(ids) > mail_in.AUTHSERV_IDS_MAX:
        return _("Enter at most %(count)d server names") % {"count": mail_in.AUTHSERV_IDS_MAX}
    if not all(mail_in.AUTHSERV_ID_RE.match(i) for i in ids):
        return _("Enter host names separated by commas, for example mx.example.com")
    return None


def _generation_errors(change: SettingsChange, current: mail_in.MailInSettings) -> dict[str, str]:
    errors: dict[str, str] = {}
    generation = change.reply_key_generation
    if type(generation) is not int or not 1 <= generation <= mail_in.KEY_GENERATION_MAX:
        errors["reply_key_generation"] = _("Enter a whole number from 1 to %(max)d") % {
            "max": mail_in.KEY_GENERATION_MAX
        }
    elif generation < current.reply_key_generation and not change.confirm_generation_jump:
        errors["reply_key_generation"] = _(
            "Moving the key generation back makes reply addresses that were revoked work again. Confirm it to save it."
        )
    elif generation - current.reply_key_generation > 1 and not change.confirm_generation_jump:
        errors["reply_key_generation"] = _(
            "Moving the key generation by more than one gives older reply addresses no grace period. "
            "Confirm the jump to save it."
        )
    until = change.reply_key_previous_until
    if until is not None and until.utcoffset() is None:
        errors["reply_key_previous_until"] = _("Enter a date and time with a time zone")
    return errors


def _choice_errors(change: SettingsChange) -> dict[str, str]:
    choices = {
        "reply_project_default": (change.reply_project_default, mail_in.ON_OFF),
        "from_match": (change.from_match, mail_in.FROM_MATCH_CHOICES),
        "auth_results": (change.auth_results, mail_in.AUTH_RESULTS_CHOICES),
        "rejection_notices": (change.rejection_notices, mail_in.ON_OFF),
    }
    return {name: _("Choose one of the options") for name, (value, allowed) in choices.items() if value not in allowed}


def warnings_for(values: mail_in.MailInSettings) -> list[str]:
    """The warnings the settings page shows for *values* (none of them stops a save)."""
    found: list[str] = []
    if values.reply_enabled and not values.reply_address_template:
        found.append(_("Replies are on but no reply address template is set: notifications carry no reply address."))
    if values.auth_results != "off" and not values.authserv_ids:
        found.append(
            _(
                "No receiving server is named: no Authentication-Results header is trusted, "
                "and no reply is verified by it."
            )
        )
    if values.from_match != "required":
        found.append(_("A reply is accepted even when its From address is not the user's own address."))
    if _LOCAL_HOSTS.match(get_settings().app_url.split("//", 1)[-1]):
        found.append(_("APP_URL is a local address: links in notifications will not work for others."))
    return found


async def _check(session: AsyncSession, change: SettingsChange, current: mail_in.MailInSettings) -> SettingsCheck:
    """Validate *change* against the current settings; nothing is written."""
    result = SettingsCheck()
    result.errors.update(_choice_errors(change))
    template_error = await _template_error(session, change.reply_address_template.strip())
    if template_error:
        result.errors["reply_address_template"] = template_error
    if ttl_error := _ttl_error(change.reply_token_ttl_days):
        result.errors["reply_token_ttl_days"] = ttl_error
    if authserv_error := _authserv_error(change.authserv_ids):
        result.errors["authserv_ids"] = authserv_error
    result.errors.update(_generation_errors(change, current))
    return result


def _stored(change: SettingsChange | mail_in.MailInSettings) -> dict[str, str]:
    """The text each key is stored as."""
    until = change.reply_key_previous_until
    return {
        mail_in.ENABLED_KEY: "true" if change.enabled else "false",
        mail_in.REPLY_ENABLED_KEY: "true" if change.reply_enabled else "false",
        mail_in.REPLY_ADDRESS_TEMPLATE_KEY: change.reply_address_template.strip(),
        mail_in.REPLY_PROJECT_DEFAULT_KEY: change.reply_project_default,
        mail_in.REPLY_TOKEN_TTL_DAYS_KEY: str(change.reply_token_ttl_days),
        mail_in.FROM_MATCH_KEY: change.from_match,
        mail_in.AUTH_RESULTS_KEY: change.auth_results,
        mail_in.AUTHSERV_IDS_KEY: ",".join(i.lower() for i in change.authserv_ids),
        mail_in.REJECTION_NOTICES_KEY: change.rejection_notices,
        mail_in.REPLY_KEY_GENERATION_KEY: str(change.reply_key_generation),
        mail_in.REPLY_KEY_PREVIOUS_UNTIL_KEY: until.astimezone(UTC).isoformat() if until is not None else "",
    }


def _previous_key_deadline(change: SettingsChange, current: mail_in.MailInSettings) -> datetime | None:
    if change.confirm_previous_key_grace or change.reply_key_previous_until is None:
        return change.reply_key_previous_until
    if change.reply_key_generation != current.reply_key_generation:
        return None
    # A retry of an unconfirmed rotation must not restore the submitted deadline.
    return current.reply_key_previous_until


async def save(
    session: AsyncSession,
    change: SettingsChange,
    *,
    actor: User,
    request: Request | None = None,
) -> SettingsCheck:
    """Validate and store *change*; returns the check (with errors, nothing was written). Does not commit."""
    # Serialize settings writers so validation and grace policy use the generation being replaced.
    await session.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(mail_in.REPLY_KEY_GENERATION_KEY, 0)))
    )
    current = await mail_in.load_mail_in_settings(session)
    result = await _check(session, change, current)
    if result.errors:
        return result
    before = _stored(current)
    after = _stored(replace(change, reply_key_previous_until=_previous_key_deadline(change, current)))
    changed = {key: value for key, value in after.items() if before.get(key) != value}
    if changed:
        await SettingsService().set_many(session, dict(changed))
        await SecurityAuditService().log_event(
            session,
            AuditEvent.MAIL_IN_SETTINGS_CHANGED,
            user_id=actor.id,
            resource_type="setting",
            details={"changes": {key: {"old": before.get(key), "new": value} for key, value in changed.items()}},
            request=request,
        )
    result.warnings = warnings_for(await mail_in.load_mail_in_settings(session))
    return result
