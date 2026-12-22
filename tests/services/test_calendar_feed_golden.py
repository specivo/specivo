"""A feed with issues, versions, sprints and recurring patterns writes the same bytes as the stored fixture.

The fixtures (``tests/fixtures/ics/feed_golden_<span>.ics``, one per issue span) were written by this test
before a refactor of the feed modules, so a change that alters the body shows
up here. Ids and change times differ between runs, so the test pins every
``updated_at`` of the world to one instant and writes each id as the name of
its object (``<issue:span>``) before comparing.

To write the fixture again after a deliberate change of the feed's content:
``SPECIVO_WRITE_FEED_FIXTURE=1`` and run this test once, then review the diff.
"""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.app_url import absolute_url
from specivo.models.issue import Issue
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.sprint import Sprint
from specivo.models.version import Version
from specivo.services.calendar_model import CalendarScope
from specivo.services.ics_service import SPAN_DUE, SPAN_SPAN, FeedOptions, build_feed, feed_host, feed_kinds
from tests.integration.calendar_world import (
    CalendarWorld,
    build_calendar_world,
    frozen_now,  # noqa: F401
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "ics"
CHANGED = datetime(2026, 11, 20, 8, 30, tzinfo=UTC)
_UID_ID = re.compile(r"\b(issue|version|sprint|pattern)-(\d+)(?=[-@])")
_URL_ID = re.compile(r"/(versions|sprints|recurring-patterns)/(\d+)/")
_URL_KIND = {"versions": "version", "sprints": "sprint", "recurring-patterns": "pattern"}


@pytest.fixture
async def cw(db_session: AsyncSession, frozen_now) -> CalendarWorld:  # noqa: F811
    world = await build_calendar_world(db_session, "ICSG")
    project_id = world.home.id
    for model in (Issue, Version, Sprint, RecurringPattern):
        await db_session.execute(update(model).where(model.project_id == project_id).values(updated_at=CHANGED))
    # The ORM update also sets the new time on the objects the session holds (synchronize_session "auto").
    await db_session.commit()
    return world


def _names(cw: CalendarWorld) -> dict[tuple[str, int], str]:
    names = {("issue", issue.id): f"issue:{name}" for name, issue in cw.issues.items()}
    names[("version", cw.version.id)] = "version"
    names[("sprint", cw.sprint.id)] = "sprint"
    names[("pattern", cw.pattern.id)] = "pattern"
    names[("pattern", cw.private_pattern.id)] = "private_pattern"
    return names


def _normalized(body: bytes, cw: CalendarWorld) -> str:
    """*body* with line folding undone, the instance's URL and host as placeholders and each id as its object's name."""
    names = _names(cw)
    text = body.decode().replace("\r\n ", "").replace("\r\n", "\n")
    text = text.replace(absolute_url("/").rstrip("/"), "<app>").replace(f"@{feed_host()}\n", "@<host>\n")
    text = _UID_ID.sub(lambda m: f"{m[1]}-<{names.get((m[1], int(m[2])), m[2])}>", text)
    return _URL_ID.sub(lambda m: f"/{m[1]}/<{names.get((_URL_KIND[m[1]], int(m[2])), m[2])}>/", text)


@pytest.mark.parametrize("span", [SPAN_DUE, SPAN_SPAN])
async def test_the_feed_body_matches_the_fixture(db_session: AsyncSession, cw: CalendarWorld, span: str) -> None:
    scope = CalendarScope("project", cw.home.key)
    body = await build_feed(db_session, cw.alex, scope, FeedOptions(feed_kinds(), issue_span=span), name="Home")
    found = _normalized(body, cw)
    for needle in ("issue-<issue:span>", "version-<version>", "sprint-<sprint>", "pattern-<pattern>", "RRULE"):
        assert needle in found
    fixture = FIXTURES / f"feed_golden_{span}.ics"
    if os.environ.get("SPECIVO_WRITE_FEED_FIXTURE") == "1":
        fixture.parent.mkdir(parents=True, exist_ok=True)
        fixture.write_text(found)
    assert found == fixture.read_text()
