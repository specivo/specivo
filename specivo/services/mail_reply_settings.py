"""Typed instance settings for issuing and verifying reply tokens."""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.mail_reply_token import ReplyTokenKeys, validate_template
from specivo.models.setting import Setting

ADDRESS_TEMPLATE = "mail_in.reply_address_template"
TTL_DAYS = "mail_in.reply_token_ttl_days"
KEY_GENERATION = "mail_in.reply_key_generation"
PREVIOUS_UNTIL = "mail_in.reply_key_previous_until"
_REPLY_KEYS = (ADDRESS_TEMPLATE, TTL_DAYS, KEY_GENERATION, PREVIOUS_UNTIL)


@dataclass(frozen=True)
class ReplyTokenSettings:
    keys: ReplyTokenKeys
    ttl_days: int = 90
    address_template: str = ""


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
    return ReplyTokenSettings(
        keys=ReplyTokenKeys(
            secret_key=get_settings().secret_key,
            generation=_integer(settings.get(KEY_GENERATION), 1) or 1,
            previous_until=_deadline(settings.get(PREVIOUS_UNTIL)),
        ),
        ttl_days=_ttl_days(settings.get(TTL_DAYS)),
        address_template=template if validate_template(template) else "",
    )
