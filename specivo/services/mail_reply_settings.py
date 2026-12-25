"""Typed instance settings for issuing and verifying reply tokens."""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.mail_reply_token import ReplyTokenKeys, validate_template
from specivo.models.setting import Setting
from specivo.services.inbound_mail.settings import (
    ENABLED_KEY,
    REPLY_ADDRESS_TEMPLATE_KEY,
    REPLY_ENABLED_KEY,
    REPLY_KEY_GENERATION_KEY,
    REPLY_KEY_PREVIOUS_UNTIL_KEY,
    REPLY_PROJECT_DEFAULT_KEY,
    REPLY_TOKEN_TTL_DAYS_KEY,
    parse_mail_in_settings,
)

ADDRESS_TEMPLATE = REPLY_ADDRESS_TEMPLATE_KEY
TTL_DAYS = REPLY_TOKEN_TTL_DAYS_KEY
KEY_GENERATION = REPLY_KEY_GENERATION_KEY
PREVIOUS_UNTIL = REPLY_KEY_PREVIOUS_UNTIL_KEY
PROJECT_REPLY_BY_EMAIL = "reply_by_email"
_SWITCH_KEYS = (ENABLED_KEY, REPLY_ENABLED_KEY, REPLY_PROJECT_DEFAULT_KEY)
_REPLY_KEYS = (ADDRESS_TEMPLATE, TTL_DAYS, KEY_GENERATION, PREVIOUS_UNTIL, *_SWITCH_KEYS)


@dataclass(frozen=True)
class ReplyTokenSettings:
    keys: ReplyTokenKeys
    ttl_days: int = 90
    address_template: str = ""
    enabled: bool = False
    reply_enabled: bool = False
    reply_project_default: str = "off"


def project_reply_by_email(settings: dict | None) -> bool | None:
    """The project's explicit choice, or None when it follows the instance default."""
    value = (settings or {}).get(PROJECT_REPLY_BY_EMAIL)
    return value if isinstance(value, bool) else None


def _integer(raw: str | None, minimum: int) -> int | None:
    try:
        value = int(raw) if raw is not None and len(raw) <= 10 else None
    except ValueError:
        return None
    return value if value is not None and minimum <= value <= 2**31 - 1 else None


def _ttl_days(raw: str | None) -> int:
    if raw is None:
        return 90
    value = _integer(raw, 0)
    if value is None:
        raise ValueError(f"{TTL_DAYS} must be a non-negative integer between 0 and {2**31 - 1}.")
    return value


def _deadline(raw: str | None) -> datetime | None:
    """Parse the grace deadline, treating a timestamp without an offset as UTC."""
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw)
        return value.replace(tzinfo=UTC) if value.utcoffset() is None else value.astimezone(UTC)
    except ValueError, OverflowError:
        return None


async def get_reply_token_settings(db: AsyncSession) -> ReplyTokenSettings:
    """Read one snapshot so the generation and grace deadline always agree."""
    rows = (await db.execute(select(Setting.key, Setting.value).where(Setting.key.in_(_REPLY_KEYS)))).all()
    settings = {key: value for key, value in rows}
    template = settings.get(ADDRESS_TEMPLATE) or ""
    switches = parse_mail_in_settings({key: settings.get(key) for key in _SWITCH_KEYS})
    return ReplyTokenSettings(
        keys=ReplyTokenKeys(
            secret_key=get_settings().secret_key,
            generation=_integer(settings.get(KEY_GENERATION), 1) or 1,
            previous_until=_deadline(settings.get(PREVIOUS_UNTIL)),
        ),
        ttl_days=_ttl_days(settings.get(TTL_DAYS)),
        address_template=template if validate_template(template) else "",
        enabled=switches.enabled,
        reply_enabled=switches.reply_enabled,
        reply_project_default=switches.reply_project_default,
    )
