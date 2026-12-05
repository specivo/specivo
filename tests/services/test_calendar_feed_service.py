"""CalendarFeedService and build_feed: the token's life, what is stored, the owner's rights at request time,
the window and the event cap.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services import calendar_issues, calendar_service, ics_service
from specivo.services.calendar_feed_service import CalendarFeedService, hash_token, well_formed
from specivo.services.calendar_model import CalendarScope
from specivo.services.ics_service import FeedOptions, build_feed, feed_kinds
from tests.ics_helpers import events, parse
from tests.integration.calendar_world import (
    BANGKOK,
    NOW,
    CalendarWorld,
    build_calendar_world,
    close,
    dated,
    frozen_now,  # noqa: F401
)
from tests.integration.feed_helpers import make_feed

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_service = CalendarFeedService()


@pytest.fixture
async def cw(db_session: AsyncSession, frozen_now) -> CalendarWorld:  # noqa: F811
    return await build_calendar_world(db_session, "ICS")


async def test_the_token_lives_until_rotated_or_revoked(db_session: AsyncSession, cw: CalendarWorld) -> None:
    feed, token = await make_feed(db_session, cw.alex)
    assert well_formed(token) and len(token) == 43
    resolved = await _service.resolve(db_session, token)
    assert resolved is not None and resolved[0].id == feed.id and resolved[1].id == cw.alex.id
    _feed, _key, new_token = await _service.rotate(db_session, cw.alex, feed.id)
    assert await _service.resolve(db_session, token) is None
    assert (await _service.resolve(db_session, new_token)) is not None
    await _service.revoke(db_session, cw.alex, feed.id)
    assert await _service.resolve(db_session, new_token) is None
    assert await _service.list(db_session, cw.alex) == []


async def test_only_the_hash_is_stored(db_session: AsyncSession, cw: CalendarWorld) -> None:
    feed, token = await make_feed(db_session, cw.alex)
    (row_text,) = (
        await db_session.execute(text("SELECT c::text FROM calendar_feeds c WHERE c.id = :id"), {"id": feed.id})
    ).one()
    assert token not in row_text
    assert hash_token(token) in row_text
    assert feed.token_prefix == token[:8]


async def test_the_owner_of_a_deactivated_account_resolves_nothing(db_session: AsyncSession, cw: CalendarWorld) -> None:
    _feed, token = await make_feed(db_session, cw.alex)
    cw.alex.status = "deactivated"
    await db_session.commit()
    assert await _service.resolve(db_session, token) is None


async def test_last_access_is_written_at_most_once_a_minute(db_session: AsyncSession, cw: CalendarWorld) -> None:
    feed, _token = await make_feed(db_session, cw.alex)
    await _service.touch(db_session, feed, NOW)
    await _service.touch(db_session, feed, NOW + timedelta(seconds=30))
    assert feed.last_accessed_at == NOW
    await _service.touch(db_session, feed, NOW + timedelta(seconds=61))
    assert feed.last_accessed_at == NOW + timedelta(seconds=61)


async def test_the_feed_is_evaluated_with_the_owners_rights_now(db_session: AsyncSession, cw: CalendarWorld) -> None:
    options = FeedOptions(feed_kinds())
    scope = CalendarScope("project", cw.home.key)
    priya = await build_feed(db_session, cw.priya, scope, options)
    alex = await build_feed(db_session, cw.alex, scope, options)
    assert cw.key("private").encode() not in priya
    assert cw.key("private").encode() in alex
    gone = await build_feed(db_session, cw.priya, CalendarScope("project", cw.world.hidden.key), options)
    assert events(parse(gone)) == []


async def test_the_cap_keeps_the_earliest_events(
    db_session: AsyncSession, cw: CalendarWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    today = NOW.astimezone(BANGKOK).date()
    for offset in range(5):
        await dated(db_session, cw, f"Capped {offset}", None, today + timedelta(days=100 + offset), assignee=cw.alex)
    monkeypatch.setattr(ics_service, "MAX_EVENTS", 3)
    body = await build_feed(db_session, cw.alex, CalendarScope("me"), FeedOptions(frozenset({"issues"})))
    found = events(parse(body))
    assert len(found) == 3
    days = [event.decoded("dtstart") for event in found]
    assert days == sorted(days) and max(days) < today + timedelta(days=100)


async def test_closed_issues_do_not_use_up_the_item_limit(
    db_session: AsyncSession, cw: CalendarWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closed issues are left out before the limit, so an open issue far ahead still reaches the feed."""
    today = NOW.astimezone(BANGKOK).date()
    for offset in range(4):
        done = await dated(
            db_session, cw, f"Done {offset}", None, today - timedelta(days=10 + offset), assignee=cw.alex
        )
        await close(db_session, cw, done)
    ahead = await dated(db_session, cw, "Far ahead", None, today + timedelta(days=300), assignee=cw.alex)
    options = FeedOptions(frozenset({"issues"}))
    open_items = len(events(parse(await build_feed(db_session, cw.alex, CalendarScope("me"), options))))
    # Exactly as many items as there are open issues: counted before the limit, the 4 earlier
    # closed issues would push the latest open one (the one far ahead) out.
    monkeypatch.setattr(calendar_issues, "MAX_ITEMS", open_items)
    monkeypatch.setattr(calendar_service, "MAX_ITEMS", open_items)
    body = await build_feed(db_session, cw.alex, CalendarScope("me"), options)
    assert ahead.display_key.encode() in body
    assert b"Done 0" not in body
