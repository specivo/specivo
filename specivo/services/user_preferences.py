"""Write one top-level key of ``users.preferences`` without touching the others.

Each write is one ``UPDATE`` that changes the stored JSONB document in the
database, so a stale in-memory copy of the user (loaded at request start,
while another request changed a different key) never writes the other key
back. The new document is put on the in-memory user afterwards, as if it had
been loaded, so the caller reads the stored value.

Keys are fixed names from code (``avatar_color``, ``calendar_week_start``,
...), never user input: :func:`_checked_key` refuses anything else.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm.attributes import set_committed_value

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.selectable import TextualSelect

    from specivo.models.user import User

#: The key that holds the avatar colour (set on first sign-in and on the preferences page).
AVATAR_COLOR_KEY = "avatar_color"

_KEY_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,63}")

# One statement each; a stored value that is not an object (old or broken data) is
# replaced by {}. The CASE is written out in both on purpose (no string building).
_SET_KEY = text(
    "UPDATE users SET preferences = jsonb_set("
    "CASE WHEN jsonb_typeof(preferences) = 'object' THEN preferences ELSE '{}'::jsonb END,"
    " ARRAY[CAST(:key AS text)], CAST(:value AS jsonb))"
    " WHERE id = :user_id RETURNING preferences"
).columns(preferences=JSONB)

_DROP_KEY = text(
    "UPDATE users SET preferences ="
    " (CASE WHEN jsonb_typeof(preferences) = 'object' THEN preferences ELSE '{}'::jsonb END)"
    " - CAST(:key AS text)"
    " WHERE id = :user_id RETURNING preferences"
).columns(preferences=JSONB)


def _checked_key(key: str) -> str:
    """*key* when it is a plain lower-case name; ValueError otherwise (a key never comes from input)."""
    if not isinstance(key, str) or not _KEY_PATTERN.fullmatch(key):
        raise ValueError(f"not a preference key: {key!r}")
    return key


async def _write(session: AsyncSession, user: User, statement: TextualSelect, params: dict[str, Any]) -> None:
    """Run *statement* for *user* and put the stored document on the in-memory object."""
    stored = (await session.execute(statement, {**params, "user_id": user.id})).scalar_one_or_none()
    if stored is None:
        raise LookupError(f"user {user.id} not found")
    set_committed_value(user, "preferences", stored)


async def set_preference_key(session: AsyncSession, user: User, key: str, value: Any) -> None:
    """Store *value* (anything JSON can hold) under *key* in *user*'s preferences; other keys stay as stored."""
    params = {"key": _checked_key(key), "value": json.dumps(value, allow_nan=False)}
    await _write(session, user, _SET_KEY, params)


async def drop_preference_key(session: AsyncSession, user: User, key: str) -> None:
    """Remove *key* from *user*'s preferences (nothing happens when it is missing); other keys stay as stored."""
    await _write(session, user, _DROP_KEY, {"key": _checked_key(key)})
