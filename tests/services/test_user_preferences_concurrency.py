"""Two sessions change different preference keys of one user from stale copies: both changes survive.

Needs real connections, so the user is committed for real and deleted at the
end (``serial``: nothing else may see it meanwhile).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from specivo.models.user import User
from specivo.services.profile_service import ProfileService
from specivo.services.week_start import PREFERENCE_KEY, set_week_start
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service, pytest.mark.serial]


async def test_two_stale_copies_write_different_keys_and_both_survive(db_engine: AsyncEngine) -> None:
    async with AsyncSession(db_engine, expire_on_commit=False) as setup:
        user = UserFactory.build(login="pref_race", preferences={"avatar_color": "#c49a3c"})
        setup.add(user)
        await setup.commit()
        user_id = user.id
    try:
        async with (
            AsyncSession(db_engine, expire_on_commit=False) as first,
            AsyncSession(db_engine, expire_on_commit=False) as second,
        ):
            # Both requests load the user before either writes.
            one = await first.get(User, user_id)
            two = await second.get(User, user_id)
            assert one is not None and two is not None
            await first.commit()
            await second.commit()

            assert await set_week_start(first, one, "monday")
            await first.commit()

            # ``two`` still holds the document without the week start.
            assert PREFERENCE_KEY not in two.preferences
            palette = AsyncMock(return_value=["#5B8C5A"])
            with patch("specivo.services.profile_service.SettingsService.get_avatar_palette", new=palette):
                await ProfileService().update_avatar_color(second, two, "#5B8C5A")
            await second.commit()

        async with AsyncSession(db_engine) as check:
            stored = (await check.execute(select(User.preferences).where(User.id == user_id))).scalar_one()
        assert stored == {"avatar_color": "#5B8C5A", PREFERENCE_KEY: "monday"}
    finally:
        async with AsyncSession(db_engine) as cleanup:
            await cleanup.execute(delete(User).where(User.id == user_id))
            await cleanup.commit()
