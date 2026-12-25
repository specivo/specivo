"""The ``mail_in.*`` instance settings, read through one typed accessor.

Stored as text in the ``settings`` table. Every value is validated here and an
unset or invalid one falls back to its default, so no caller parses strings
and a bad value can never turn a check off. Everything defaults to off: an
upgrade changes nothing until an administrator turns incoming mail on.

The Celery worker reads them from the database on every run; nothing is cached
across processes.

Only ``mail_in.enabled`` is used by the core itself (no polling and no
processing while it is off). The other keys belong to the reply-by-email
handler and are read here so that there is one place that knows their
defaults. They are changed through the incoming mail settings page, which
also writes the ``mail_in_settings_changed`` audit event.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.setting import Setting

logger = logging.getLogger(__name__)

PREFIX = "mail_in."

ENABLED_KEY = "mail_in.enabled"
REPLY_ENABLED_KEY = "mail_in.reply_enabled"
REPLY_ADDRESS_TEMPLATE_KEY = "mail_in.reply_address_template"
REPLY_PROJECT_DEFAULT_KEY = "mail_in.reply_project_default"
REPLY_TOKEN_TTL_DAYS_KEY = "mail_in.reply_token_ttl_days"  # noqa: S105 - a settings key, not a secret
FROM_MATCH_KEY = "mail_in.from_match"
AUTH_RESULTS_KEY = "mail_in.auth_results"
AUTHSERV_IDS_KEY = "mail_in.authserv_ids"
REJECTION_NOTICES_KEY = "mail_in.rejection_notices"
REPLY_KEY_GENERATION_KEY = "mail_in.reply_key_generation"
REPLY_KEY_PREVIOUS_UNTIL_KEY = "mail_in.reply_key_previous_until"

#: Every key this module reads.
MAIL_IN_SETTING_KEYS: frozenset[str] = frozenset(
    {
        ENABLED_KEY,
        REPLY_ENABLED_KEY,
        REPLY_ADDRESS_TEMPLATE_KEY,
        REPLY_PROJECT_DEFAULT_KEY,
        REPLY_TOKEN_TTL_DAYS_KEY,
        FROM_MATCH_KEY,
        AUTH_RESULTS_KEY,
        AUTHSERV_IDS_KEY,
        REJECTION_NOTICES_KEY,
        REPLY_KEY_GENERATION_KEY,
        REPLY_KEY_PREVIOUS_UNTIL_KEY,
    }
)

ON_OFF = ("on", "off")
FROM_MATCH_CHOICES = ("required", "warn", "off")
AUTH_RESULTS_CHOICES = ("when_present", "required", "off")

#: Bounds of the numeric settings.
TOKEN_TTL_MAX_DAYS = 3650
KEY_GENERATION_MAX = 1_000_000
#: The longest reply address template accepted (an address is at most 320 characters).
TEMPLATE_MAX = 320
AUTHSERV_IDS_MAX = 20
#: An ``authserv-id`` is a host name-like token (RFC 8601: a value, usually the receiving host).
AUTHSERV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-_]{0,252}$")

_TRUE = frozenset({"true", "1", "yes", "on"})
_FALSE = frozenset({"false", "0", "no", "off", ""})


@dataclass(frozen=True, slots=True)
class MailInSettings:
    """The incoming mail settings, every one valid."""

    enabled: bool = False
    reply_enabled: bool = False
    reply_address_template: str = ""
    reply_project_default: str = "off"
    reply_token_ttl_days: int = 90
    from_match: str = "required"
    auth_results: str = "when_present"
    authserv_ids: tuple[str, ...] = ()
    rejection_notices: str = "on"
    reply_key_generation: int = 1
    reply_key_previous_until: datetime | None = None


_DEFAULTS = MailInSettings()


def _invalid(key: str) -> None:
    # The key only: a value an administrator typed is not for the log.
    logger.warning("Invalid value for instance setting %s; using its default", key)


def _bool(stored: Mapping[str, str | None], key: str, default: bool) -> bool:
    value = stored.get(key)
    if value is None:
        return default
    folded = value.strip().lower()
    if folded in _TRUE:
        return True
    if folded in _FALSE:
        return False
    _invalid(key)
    return default


def _choice(stored: Mapping[str, str | None], key: str, choices: tuple[str, ...], default: str) -> str:
    value = stored.get(key)
    if value is None or not value.strip():
        return default
    folded = value.strip().lower()
    if folded in choices:
        return folded
    _invalid(key)
    return default


def _int(stored: Mapping[str, str | None], key: str, default: int, low: int, high: int) -> int:
    value = stored.get(key)
    if value is None or not value.strip():
        return default
    try:
        number = int(value.strip())
    except ValueError:
        _invalid(key)
        return default
    if not low <= number <= high:
        _invalid(key)
        return default
    return number


def _template(stored: Mapping[str, str | None]) -> str:
    value = (stored.get(REPLY_ADDRESS_TEMPLATE_KEY) or "").strip()
    if len(value) > TEMPLATE_MAX or any(c.isspace() or ord(c) < 32 for c in value):
        _invalid(REPLY_ADDRESS_TEMPLATE_KEY)
        return _DEFAULTS.reply_address_template
    return value


def _authserv_ids(stored: Mapping[str, str | None]) -> tuple[str, ...]:
    value = stored.get(AUTHSERV_IDS_KEY) or ""
    ids = [part.strip() for part in value.split(",") if part.strip()]
    if len(ids) > AUTHSERV_IDS_MAX or not all(AUTHSERV_ID_RE.match(i) for i in ids):
        # Fail closed: with an invalid list no Authentication-Results header is trusted.
        _invalid(AUTHSERV_IDS_KEY)
        return ()
    return tuple(dict.fromkeys(i.lower() for i in ids))


def _datetime(stored: Mapping[str, str | None], key: str) -> datetime | None:
    value = (stored.get(key) or "").strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        _invalid(key)
        return None
    if parsed.tzinfo is None:
        _invalid(key)
        return None
    return parsed


def parse_mail_in_settings(stored: Mapping[str, str | None]) -> MailInSettings:
    """The settings from the stored ``mail_in.*`` values (other keys are ignored)."""
    d = _DEFAULTS
    return MailInSettings(
        enabled=_bool(stored, ENABLED_KEY, d.enabled),
        reply_enabled=_bool(stored, REPLY_ENABLED_KEY, d.reply_enabled),
        reply_address_template=_template(stored),
        reply_project_default=_choice(stored, REPLY_PROJECT_DEFAULT_KEY, ON_OFF, d.reply_project_default),
        reply_token_ttl_days=_int(stored, REPLY_TOKEN_TTL_DAYS_KEY, d.reply_token_ttl_days, 0, TOKEN_TTL_MAX_DAYS),
        from_match=_choice(stored, FROM_MATCH_KEY, FROM_MATCH_CHOICES, d.from_match),
        auth_results=_choice(stored, AUTH_RESULTS_KEY, AUTH_RESULTS_CHOICES, d.auth_results),
        authserv_ids=_authserv_ids(stored),
        rejection_notices=_choice(stored, REJECTION_NOTICES_KEY, ON_OFF, d.rejection_notices),
        reply_key_generation=_int(stored, REPLY_KEY_GENERATION_KEY, d.reply_key_generation, 1, KEY_GENERATION_MAX),
        reply_key_previous_until=_datetime(stored, REPLY_KEY_PREVIOUS_UNTIL_KEY),
    )


async def load_mail_in_settings(session: AsyncSession) -> MailInSettings:
    """The current settings, read from the database."""
    rows = await session.execute(
        select(Setting.key, Setting.value).where(Setting.key.in_(sorted(MAIL_IN_SETTING_KEYS)))
    )
    return parse_mail_in_settings({key: value for key, value in rows.all()})


async def mail_in_enabled(session: AsyncSession) -> bool:
    """Whether the instance switch ``mail_in.enabled`` is on."""
    value = await session.scalar(select(Setting.value).where(Setting.key == ENABLED_KEY))
    return _bool({ENABLED_KEY: value}, ENABLED_KEY, _DEFAULTS.enabled)
