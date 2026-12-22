"""Which day a person's week starts on: their ``calendar_week_start`` preference, else their language.

The preference lives in ``users.preferences`` (JSONB) under
:data:`PREFERENCE_KEY` as ``monday``, ``sunday`` or ``saturday``; missing (or
anything else) means "as in my language". The language's week start is
CLDR's for the language's likely region: ``en`` is ``en_Latn_US`` (Sunday),
``th`` Thailand (Sunday), ``fr`` France (Monday). Days are numbered as
:meth:`datetime.date.weekday` numbers them: Monday 0 to Sunday 6.
"""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING

from babel.core import Locale, UnknownLocaleError, get_global

from specivo.services.user_preferences import drop_preference_key, set_preference_key

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from specivo.models.user import User

#: The key in ``users.preferences``.
PREFERENCE_KEY = "calendar_week_start"
#: The form value for "as in my language" (an empty form field reaches the handler as missing).
FOLLOW_LANGUAGE = "auto"
MONDAY, SATURDAY, SUNDAY = 0, 5, 6
#: The preference values and the weekday each names, in the order the form offers them.
WEEK_STARTS: dict[str, int] = {"monday": MONDAY, "sunday": SUNDAY, "saturday": SATURDAY}


@lru_cache(maxsize=64)
def language_week_start(language: str) -> int:
    """The first weekday of *language*'s likely region (Monday when the language is unknown)."""
    code = (language or "").replace("-", "_").strip()
    try:
        parsed = Locale.parse(code)
        if parsed.territory is None:
            likely = get_global("likely_subtags").get(parsed.language)
            parsed = Locale.parse(likely) if likely else parsed
        return int(parsed.first_week_day)
    except UnknownLocaleError, ValueError, TypeError, LookupError:
        return MONDAY


def _preferences(user: User) -> dict[str, object]:
    """The user's preferences, or an empty dict when the stored value is not an object."""
    return user.preferences if isinstance(user.preferences, dict) else {}


def week_start_preference(user: User) -> str:
    """The user's stored choice (a key of :data:`WEEK_STARTS`), or "" for "as in my language"."""
    value = _preferences(user).get(PREFERENCE_KEY, "")
    return value if isinstance(value, str) and value in WEEK_STARTS else ""


def first_weekday(user: User) -> int:
    """The weekday *user*'s weeks start on: the preference, else their language's."""
    chosen = week_start_preference(user)
    return WEEK_STARTS[chosen] if chosen else language_week_start(user.language or "en")


async def set_week_start(session: AsyncSession, user: User, value: str) -> bool:
    """Store *value* (a key of :data:`WEEK_STARTS`; "" or ``auto`` follows the language); False for another value.

    Only this key is written (atomically in the database); the user's other preferences stay as stored.
    """
    if value == FOLLOW_LANGUAGE:
        value = ""
    if value and value not in WEEK_STARTS:
        return False
    if value:
        await set_preference_key(session, user, PREFERENCE_KEY, value)
    else:
        await drop_preference_key(session, user, PREFERENCE_KEY)
    return True
