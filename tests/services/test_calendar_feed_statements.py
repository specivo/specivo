"""The feed build resolves its scope and window once: it hands them to the calendar items, which reuse them.

Before, ``CalendarService.items`` resolved the scope again (the project and
the owner's right to read its issues), so every build of a project feed ran
those statements twice. A wrapper replays that path: it hands the items the
scope as written and the window's bounds instead, so they resolve both again.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.time_window import TimeWindow
from specivo.services import calendar_access, calendar_service, ics_service
from specivo.services.calendar_model import CalendarScope, CalendarWindow, ResolvedScope
from specivo.services.ics_service import FEED_ISSUES, FeedOptions, build_feed
from specivo.services.permission_service import clear_role_cache
from specivo.testing.sql_recorder import recorded_statements
from tests.integration.calendar_world import (
    CalendarWorld,
    build_calendar_world,
    frozen_now,  # noqa: F401
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_OPTIONS = FeedOptions(frozenset({FEED_ISSUES}))


@pytest.fixture
async def cw(db_session: AsyncSession, frozen_now) -> CalendarWorld:  # noqa: F811
    return await build_calendar_world(db_session, "ICSN")


async def _count(session: AsyncSession, call: Any, *, cold: bool = True) -> int:
    """The statements *call* runs; *cold* empties the session's role cache first."""
    if cold:
        clear_role_cache(session)
    with recorded_statements(session) as statements:
        await call()
    return len(statements)


async def test_a_project_feed_resolves_its_scope_once(
    db_session: AsyncSession, cw: CalendarWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = CalendarScope("project", cw.home.key)
    calls: list[CalendarScope] = []
    real_resolve = calendar_access.resolve_scope

    async def counted_resolve(session: AsyncSession, reader: Any, wanted: CalendarScope) -> Any:
        calls.append(wanted)
        return await real_resolve(session, reader, wanted)

    async def build() -> bytes:
        return await build_feed(db_session, cw.alex, scope, _OPTIONS)

    # Warm up whatever a first build loads once (settings, lookups), so the counts compare like with like.
    first = await build()
    monkeypatch.setattr(calendar_access, "resolve_scope", counted_resolve)
    monkeypatch.setattr(calendar_service, "resolve_scope", counted_resolve)
    monkeypatch.setattr("specivo.services.ics_service.resolve_scope", counted_resolve)
    now = await _count(db_session, build)
    assert calls == [scope]

    # The second resolve of the legacy path finds the roles and the project the first one cached
    # (``project_key_cache``): count one like it. It may cost no statement at all, so the saving the
    # build makes is whatever this costs, and the call counts below are what pins "once".
    await _count(db_session, lambda: real_resolve(db_session, cw.alex, scope))
    second_resolve = await _count(db_session, lambda: real_resolve(db_session, cw.alex, scope), cold=False)

    real_items = calendar_service.CalendarService.items

    async def legacy_items(
        self: Any,
        session: AsyncSession,
        reader: Any,
        resolved: ResolvedScope,
        frame: CalendarWindow,
        *args: Any,
        **kw: Any,
    ) -> Any:
        # What the build passed before: the scope as written and the window's bounds, for the items to resolve again.
        window = TimeWindow(since=frame.since, until=frame.until)
        days = ics_service.DAYS_BACK + ics_service.DAYS_AHEAD + 1
        return await real_items(
            self, session, reader, resolved.scope, window, *args, now=frame.now, max_days=days, **kw
        )

    monkeypatch.setattr(calendar_service.CalendarService, "items", legacy_items)
    calls.clear()
    before = await _count(db_session, build)
    assert calls == [scope, scope]
    assert before - now == second_resolve
    assert await build() == first
