"""Who sees a meeting on the agenda, the calendar pages and the ICS feeds: the same readers on all three.

A restricted meeting and a restricted series (``visibility: participants``)
are read by: ``participant`` (takes part: the positive control on every
surface), ``member`` (a project member who does not take part), ``issues_only``
(a member without ``view_meetings``) and ``neighbour`` (a member of another
project). Each check searches the whole answer for the title string. With
the meetings module switched off, the project's meetings leave all three
surfaces, also for the participant.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.meeting import MODULE_MEETINGS
from specivo.models.project import EnabledModule
from tests.ics_helpers import events, parse
from tests.integration.feed_helpers import fetch, fresh, make_feed
from tests.integration.meeting_calendar_world import (  # noqa: F401
    build_calendar_meetings_world,
    frozen_clock,
    materialise,
    meeting,
    page,
    patch_meeting,
    series,
)
from tests.integration.meeting_world import World, call

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

MEETING_TITLE = "Restricted board review"
SERIES_TITLE = "Restricted salary sync"


@pytest.fixture
async def world(db_session: AsyncSession, frozen_clock) -> World:  # noqa: F811
    return await build_calendar_meetings_world(db_session, "MCV")


async def _restricted(client: AsyncClient, world: World) -> None:
    await meeting(client, world, title=MEETING_TITLE, visibility="participants")
    await series(client, world, name=SERIES_TITLE, title=SERIES_TITLE, visibility="participants")


async def _surfaces(client: AsyncClient, db: AsyncSession, world: World, who: str) -> dict[str, str]:
    """Every surface *who* can read, as text: the agenda (own and project), the pages and the feeds."""
    reader = world.user(who)
    key = world.project.key
    out: dict[str, str] = {}
    for scope in ("me", f"project:{key}"):
        resp = await call(
            client,
            world,
            who,
            "GET",
            "/api/v1/agenda/",
            params={"since": "2026-11-30", "until": "2026-12-14", "scope": scope},
        )
        out[f"agenda {scope}"] = resp.text if resp.status_code == 200 else ""
    for name, url in (
        ("my agenda page", "/calendar/?date=2026-12-01"),
        ("my month", "/calendar/?view=month&date=2026-12-01"),
        ("my week", "/calendar/?view=week&date=2026-12-03"),
        ("project month", f"/projects/{key}/calendar/?view=month&date=2026-12-01"),
        ("project week", f"/projects/{key}/calendar/?view=week&date=2026-12-03"),
    ):
        resp = await page(client, reader, url)
        assert resp.status_code in (200, 404), (name, resp.status_code)
        out[name] = resp.text
    for name, project in (("my feed", None), ("project feed", key)):
        if project is not None and who == "neighbour":
            continue  # a project the reader may not read has no feed
        _feed, token = await make_feed(db, reader, project=project, name=name)
        resp = await fetch(client, token)
        assert resp.status_code == 200, resp.text
        out[name] = resp.text
    return out


async def test_restricted_meetings_and_series_reach_only_their_participants_on_every_surface(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await _restricted(client, world)

    seen = await _surfaces(client, db_session, world, "participant")
    for surface in (
        "agenda me",
        f"agenda project:{world.project.key}",
        "my month",
        "my week",
        "project month",
        "my feed",
        "project feed",
    ):
        assert MEETING_TITLE in seen[surface], surface
        assert SERIES_TITLE in seen[surface], surface

    for who in ("member", "issues_only", "neighbour"):
        for surface, text in (await _surfaces(client, db_session, world, who)).items():
            assert MEETING_TITLE not in text, (who, surface)
            assert SERIES_TITLE not in text, (who, surface)


async def test_an_open_meeting_reaches_members_with_view_meetings_only(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await meeting(client, world, title="Open retrospective")
    member = await _surfaces(client, db_session, world, "member")
    assert "Open retrospective" in member[f"agenda project:{world.project.key}"]
    assert "Open retrospective" in member["project month"] and "Open retrospective" in member["project feed"]
    for who in ("issues_only", "neighbour"):
        for surface, text in (await _surfaces(client, db_session, world, who)).items():
            assert "Open retrospective" not in text, (who, surface)


async def test_switching_the_module_off_hides_the_projects_meetings_everywhere(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await meeting(client, world, title="Quarterly review")
    await series(client, world, name="Standup", title="Morning standup")
    before = await _surfaces(client, db_session, world, "participant")
    assert "Quarterly review" in before["agenda me"] and "Morning standup" in before["my feed"]
    assert "Quarterly review" in before["my month"]

    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == world.project.id, EnabledModule.name == MODULE_MEETINGS)
    )
    await db_session.commit()
    for surface, text in (await _surfaces(client, db_session, world, "participant")).items():
        assert "Quarterly review" not in text, surface
        assert "Morning standup" not in text, surface


async def test_an_administrators_feed_carries_only_the_restricted_meetings_they_are_in(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    # A feed URL is handed to another calendar service: the administrator reads restricted meetings in
    # Specivo, but their feed holds only those they take part in or wrote, like anyone's.
    await _restricted(client, world)
    key = world.project.key
    admin = await _surfaces(client, db_session, world, "admin")
    assert MEETING_TITLE in admin[f"agenda project:{key}"] and SERIES_TITLE in admin[f"agenda project:{key}"]
    for surface in ("my feed", "project feed"):
        assert MEETING_TITLE not in admin[surface], surface
        assert SERIES_TITLE not in admin[surface], surface
    # The manager wrote both without taking part: the author's feed keeps them.
    _feed, token = await make_feed(db_session, world.user("manager"), project=key, name="author feed")
    text = (await fetch(client, token)).text
    assert MEETING_TITLE in text and SERIES_TITLE in text


async def test_edits_to_a_hidden_occurrence_do_not_reach_the_series_event_of_a_feed(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    # An open series; one occurrence becomes a restricted meeting (its participants come from the series:
    # the member is not one).
    planned = await series(client, world, name="Open planning", title="Open planning")
    hidden = await materialise(client, world, planned["id"], "2026-12-14T03:00:00Z")
    await patch_meeting(client, world, hidden, visibility="participants")
    feed, token = await make_feed(db_session, world.user("member"), project=world.project.key, name="m")

    def series_event(text: str) -> tuple[str, str, str]:
        uid = f"meeting-series-{planned['id']}@"
        (event,) = [e for e in events(parse(text.encode())) if str(e.get("uid")).startswith(uid)]
        assert str(event.get("summary")) == f"{world.project.key} Open planning"
        return str(event.get("sequence")), event.get("dtstamp").to_ical().decode(), str(event.get("exdate"))

    before = series_event((await fetch(client, token)).text)
    for title in ("Board pay review", "Board pay review, second pass"):
        await patch_meeting(client, world, hidden, title=title, location="Room 12")
    after = series_event((await fresh(client, feed, token)).text)
    assert after == before
