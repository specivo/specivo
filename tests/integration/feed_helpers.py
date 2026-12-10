"""Shared helpers for the calendar feed tests: make a feed, fetch its URL, drop its cache.

Not a test module. The world is :mod:`tests.integration.calendar_world`
("now" is 2026-12-02T18:00Z, already 3 December in Bangkok).
"""

from __future__ import annotations

from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.calendar_feed import CalendarFeed
from specivo.models.user import User
from specivo.schemas.calendar_feed import CalendarFeedCreate
from specivo.services.calendar_feed_delivery import drop_cache
from specivo.services.calendar_feed_service import CalendarFeedService, feed_path


async def make_feed(
    db: AsyncSession,
    owner: User,
    *,
    project: str | None = None,
    kinds: list[str] | None = None,
    issue_span: str = "due",
    name: str = "My items",
) -> tuple[CalendarFeed, str]:
    """A committed feed of *owner* (scope ``me``, or ``project`` when *project* is given) and its token."""
    data = CalendarFeedCreate(
        name=name,
        scope="project" if project else "me",
        project=project,
        kinds=kinds,
        issue_span=issue_span,  # type: ignore[arg-type]
    )
    feed, _key, token = await CalendarFeedService().create(db, owner, data)
    await db.commit()
    return feed, token


async def fetch(client: AsyncClient, token: str, *, prefix: str = "", **headers: str) -> Response:
    """GET the feed URL of *token* (no authentication)."""
    return await client.get(f"{prefix}{feed_path(token)}", headers=headers)


async def fresh(client: AsyncClient, feed: CalendarFeed, token: str) -> Response:
    """Fetch the feed after dropping its 60-second cache (for a read after a change)."""
    await drop_cache(feed)
    return await fetch(client, token)
