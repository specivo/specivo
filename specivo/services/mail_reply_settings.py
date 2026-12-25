"""Typed instance settings for issuing and verifying reply tokens."""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.mail_reply_token import ReplyTokenKeys, validate_template
from specivo.services.settings_service import SettingsService

ADDRESS_TEMPLATE = "mail_in.reply_address_template"
TTL_DAYS = "mail_in.reply_token_ttl_days"
KEY_GENERATION = "mail_in.reply_key_generation"
PREVIOUS_UNTIL = "mail_in.reply_key_previous_until"


@dataclass(frozen=True)
class ReplyTokenSettings:
    keys: ReplyTokenKeys
    ttl_days: int = 90
    address_template: str = ""


def _integer(raw: str | None, minimum: int, default: int) -> int:
    try:
        value = int(raw) if raw is not None and len(raw) <= 10 else default
    except ValueError:
        return default
    return value if minimum <= value <= 2**31 - 1 else default


def _deadline(raw: str | None) -> datetime | None:
    try:
        value = datetime.fromisoformat(raw) if raw else None
        return value.astimezone(UTC) if value is not None and value.utcoffset() is not None else None
    except ValueError, OverflowError:
        return None


async def get_reply_token_settings(db: AsyncSession) -> ReplyTokenSettings:
    """Read one snapshot so the generation and grace deadline always agree."""
    settings = await SettingsService().get_all(db)
    template = settings.get(ADDRESS_TEMPLATE) or ""
    return ReplyTokenSettings(
        keys=ReplyTokenKeys(
            secret_key=get_settings().secret_key,
            generation=_integer(settings.get(KEY_GENERATION), 1, 1),
            previous_until=_deadline(settings.get(PREVIOUS_UNTIL)),
        ),
        ttl_days=_integer(settings.get(TTL_DAYS), 0, 90),
        address_template=template if validate_template(template) else "",
    )
