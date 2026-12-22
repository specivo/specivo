"""Single preference keys are written in the database, one key at a time.

A stale in-memory user (loaded before another change of a different key)
never writes that other key back: neither through the helper nor through the
week start and avatar colour services. The other callers (issue list view,
activity page size, version sort, sign-in) are covered by their integration
tests in tests/integration/.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import bindparam, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.user import User
from specivo.services.profile_service import ProfileService
from specivo.services.user_preferences import drop_preference_key, set_preference_key
from specivo.services.week_start import PREFERENCE_KEY, set_week_start
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_STORE = text("UPDATE users SET preferences = :p WHERE id = :id").bindparams(bindparam("p", type_=JSONB))


async def _user(db: AsyncSession, preferences: dict) -> User:
    user = UserFactory.build(preferences=preferences)
    db.add(user)
    await db.flush()
    return user


async def _stored(db: AsyncSession, user: User) -> object:
    """The document in the row, read past the identity map."""
    return (await db.execute(text("SELECT preferences FROM users WHERE id = :id"), {"id": user.id})).scalar_one()


async def _change_behind(db: AsyncSession, user: User, preferences: object) -> None:
    """Change the row as another request would; the loaded *user* keeps its old copy."""
    await db.execute(_STORE, {"p": preferences, "id": user.id})


async def test_setting_a_key_keeps_a_key_changed_since_the_user_was_loaded(db_session: AsyncSession) -> None:
    user = await _user(db_session, {"avatar_color": "#c49a3c"})
    await _change_behind(db_session, user, {"avatar_color": "#5B8C5A", "notifications": {"agent_activity": "none"}})
    assert user.preferences == {"avatar_color": "#c49a3c"}  # stale

    await set_preference_key(db_session, user, "activity_per_page", 50)

    expected = {"avatar_color": "#5B8C5A", "notifications": {"agent_activity": "none"}, "activity_per_page": 50}
    assert user.preferences == expected
    assert await _stored(db_session, user) == expected


async def test_setting_a_key_replaces_its_value_and_keeps_its_type(db_session: AsyncSession) -> None:
    user = await _user(db_session, {"activity_per_page": 25, "theme": "dark"})
    await set_preference_key(db_session, user, "activity_per_page", 100)
    await set_preference_key(db_session, user, "flags", {"compact": True, "order": ["a", "b"]})
    assert await _stored(db_session, user) == {
        "activity_per_page": 100,
        "theme": "dark",
        "flags": {"compact": True, "order": ["a", "b"]},
    }


async def test_dropping_a_key_keeps_the_others_and_a_missing_key_is_a_no_op(db_session: AsyncSession) -> None:
    user = await _user(db_session, {"avatar_color": "#c49a3c"})
    await _change_behind(db_session, user, {"avatar_color": "#c49a3c", PREFERENCE_KEY: "monday", "theme": "dark"})

    await drop_preference_key(db_session, user, PREFERENCE_KEY)
    assert user.preferences == {"avatar_color": "#c49a3c", "theme": "dark"}

    await drop_preference_key(db_session, user, PREFERENCE_KEY)
    assert await _stored(db_session, user) == {"avatar_color": "#c49a3c", "theme": "dark"}


@pytest.mark.parametrize("stored", [["broken"], "text", 7])
async def test_a_stored_value_that_is_not_an_object_is_replaced(db_session: AsyncSession, stored: object) -> None:
    user = await _user(db_session, {})
    await _change_behind(db_session, user, stored)
    await set_preference_key(db_session, user, "theme", "dark")
    assert await _stored(db_session, user) == {"theme": "dark"}

    await _change_behind(db_session, user, stored)
    await drop_preference_key(db_session, user, "theme")
    assert await _stored(db_session, user) == {}


@pytest.mark.parametrize("key", ["", "Avatar", "a b", "a,b", "{a}", "x" * 65, "a'; DROP TABLE users; --", None])
async def test_a_key_that_is_not_a_plain_name_is_refused(db_session: AsyncSession, key: object) -> None:
    user = await _user(db_session, {"theme": "dark"})
    with pytest.raises(ValueError, match="not a preference key"):
        await set_preference_key(db_session, user, key, "x")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="not a preference key"):
        await drop_preference_key(db_session, user, key)  # type: ignore[arg-type]
    assert await _stored(db_session, user) == {"theme": "dark"}


async def test_a_user_without_a_row_raises(db_session: AsyncSession) -> None:
    ghost = UserFactory.build(id=987_654_321, preferences={})
    with pytest.raises(LookupError):
        await set_preference_key(db_session, ghost, "theme", "dark")


async def test_week_start_writes_only_its_key(db_session: AsyncSession) -> None:
    user = await _user(db_session, {"avatar_color": "#c49a3c"})
    await _change_behind(db_session, user, {"avatar_color": "#7B68AE"})

    assert await set_week_start(db_session, user, "saturday")
    assert await _stored(db_session, user) == {"avatar_color": "#7B68AE", PREFERENCE_KEY: "saturday"}

    assert await set_week_start(db_session, user, "auto")
    assert await _stored(db_session, user) == {"avatar_color": "#7B68AE"}

    assert await set_week_start(db_session, user, "sunday") and await set_week_start(db_session, user, "")
    assert not await set_week_start(db_session, user, "friday")
    assert user.preferences == {"avatar_color": "#7B68AE"}


async def test_avatar_colour_writes_only_its_key(db_session: AsyncSession) -> None:
    user = await _user(db_session, {"avatar_color": "#c49a3c"})
    await _change_behind(db_session, user, {"avatar_color": "#c49a3c", PREFERENCE_KEY: "monday"})
    palette = AsyncMock(return_value=["#5B8C5A", "#c49a3c"])
    with patch("specivo.services.profile_service.SettingsService.get_avatar_palette", new=palette):
        await ProfileService().update_avatar_color(db_session, user, "#5B8C5A")
    assert user.preferences == {"avatar_color": "#5B8C5A", PREFERENCE_KEY: "monday"}


async def test_a_pending_change_of_another_column_is_kept(db_session: AsyncSession) -> None:
    """The UPDATE flushes first, so a change made on the object before it is not lost."""
    user = await _user(db_session, {})
    user.timezone = "Asia/Bangkok"
    user_id = user.id
    await set_preference_key(db_session, user, "theme", "dark")
    db_session.expire_all()
    reloaded = (await db_session.execute(select(User).where(User.id == user_id))).scalar_one()
    assert reloaded.timezone == "Asia/Bangkok" and reloaded.preferences == {"theme": "dark"}


async def test_a_pending_change_of_the_document_itself_is_merged(db_session: AsyncSession) -> None:
    """An unflushed whole-document change is flushed first, then the key is merged into it."""
    user = await _user(db_session, {})
    user.preferences = {"theme": "dark"}
    await set_preference_key(db_session, user, "activity_per_page", 50)
    assert await _stored(db_session, user) == {"theme": "dark", "activity_per_page": 50}


async def test_a_value_json_cannot_hold_is_refused(db_session: AsyncSession) -> None:
    user = await _user(db_session, {"theme": "dark"})
    with pytest.raises(ValueError, match="Out of range float"):
        await set_preference_key(db_session, user, "ratio", float("nan"))
    assert await _stored(db_session, user) == {"theme": "dark"}
