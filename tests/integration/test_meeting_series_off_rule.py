"""Prepared meetings that fall off a changed series rule: REST ``off_rule_meetings``, the series page, delete.

The world is :mod:`tests.integration.meeting_world` (prefix ``MSO``):
``author`` manages meetings, ``deleter`` also deletes them, ``member`` only
views them, ``outsider`` is no member. The series repeats on Mondays at 06:00
in ``Asia/Bangkok`` from next week; a rule change to Tuesday leaves the
meetings prepared for Mondays off the rule. They are never moved or cancelled.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, time, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.meeting import Meeting
from specivo.models.meeting_series import MeetingSeries
from specivo.models.user import User
from tests.integration.meeting_world import World, build_world, call
from tests.integration.test_meeting_series_pages import (
    get,
    make_series,
    next_monday,
    occurrence_at,
    post_form,
    series_base,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

TUESDAY_RULE = {"freq": "weekly", "byday": ["TU"]}


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "MSO")
    await db_session.execute(
        update(User).where(User.id.in_([u.id for u in w.users.values()])).values(timezone="Asia/Bangkok", language="en")
    )
    await db_session.commit()
    return w


def _api(world: World) -> str:
    return f"/api/v1/projects/{world.project.key}/meeting-series/"


async def _prepare(client: AsyncClient, world: World, series_id: int, n: int, *, cancel: bool = False) -> dict:
    resp = await call(
        client,
        world,
        "author",
        "POST",
        f"{_api(world)}{series_id}/occurrences/",
        json={"occurrence_at": occurrence_at(n), "cancel": cancel},
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


async def _to_tuesday(client: AsyncClient, world: World, series: dict) -> dict:
    resp = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{_api(world)}{series['id']}/",
        json={"lock_version": series["lock_version"], "recurrence": TUESDAY_RULE},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _off_rule(client: AsyncClient, world: World, who: str, series_id: int) -> list[int]:
    resp = await call(client, world, who, "GET", f"{_api(world)}{series_id}/")
    assert resp.status_code == 200, resp.text
    return resp.json()["off_rule_meetings"]


async def _world_with_off_rule(client: AsyncClient, world: World) -> tuple[dict, list[int]]:
    """A Monday series with occurrences 0 and 1 prepared and 2 skipped, then moved to Tuesday."""
    series = await make_series(client, world)
    numbers = [(await _prepare(client, world, series["id"], n))["number"] for n in (0, 1)]
    await _prepare(client, world, series["id"], 2, cancel=True)
    return await _to_tuesday(client, world, series), numbers


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


async def test_rule_change_lists_prepared_meetings_off_the_rule_and_keeps_them(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    series = await make_series(client, world)
    first = await _prepare(client, world, series["id"], 0)
    assert (await _off_rule(client, world, "author", series["id"])) == []

    numbers = [first["number"], (await _prepare(client, world, series["id"], 1))["number"]]
    skipped = await _prepare(client, world, series["id"], 2, cancel=True)
    changed = await _to_tuesday(client, world, series)
    # The PATCH answer names them; the skipped (cancelled) occurrence is not flagged.
    assert changed["off_rule_meetings"] == numbers
    assert skipped["number"] not in changed["off_rule_meetings"]
    # Never moved or cancelled: the meeting keeps its Monday time and its status.
    kept = await call(client, world, "author", "GET", f"{world.base}{first['number']}/")
    assert (kept.json()["starts_at"], kept.json()["status"]) == (first["starts_at"], "scheduled")
    listed = await call(client, world, "member", "GET", _api(world))
    assert listed.json()["items"][0]["off_rule_meetings"] == numbers


async def test_moved_meeting_that_fits_again_and_past_meetings_are_not_flagged(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    series, (first, second) = await _world_with_off_rule(client, world)
    meeting = (await call(client, world, "author", "GET", f"{world.base}{second}/")).json()
    tuesday = datetime.combine(next_monday() + timedelta(weeks=1, days=1), time(6, 0))
    moved = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{world.base}{second}/",
        json={"lock_version": meeting["lock_version"], "starts_at": tuesday.isoformat(), "ends_at": None},
    )
    assert moved.status_code == 200, moved.text
    assert (await _off_rule(client, world, "author", series["id"])) == [first]

    # A meeting that already started is history: never flagged.
    past = datetime.now(UTC) - timedelta(hours=1)
    await db_session.execute(
        update(Meeting)
        .where(Meeting.project_id == world.project.id, Meeting.number == first)
        .values(starts_at=past, ends_at=None)
    )
    await db_session.commit()
    assert (await _off_rule(client, world, "author", series["id"])) == []


async def test_a_meeting_the_reader_may_not_open_is_not_counted(client: AsyncClient, world: World) -> None:
    series, (first, second) = await _world_with_off_rule(client, world)
    meeting = (await call(client, world, "author", "GET", f"{world.base}{second}/")).json()
    restricted = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{world.base}{second}/",
        json={"lock_version": meeting["lock_version"], "visibility": "participants"},
    )
    assert restricted.status_code == 200, restricted.text
    assert (await _off_rule(client, world, "author", series["id"])) == [first, second]
    assert (await _off_rule(client, world, "member", series["id"])) == [first]


# ---------------------------------------------------------------------------
# The series page
# ---------------------------------------------------------------------------


async def test_notice_on_the_series_page_by_role(client: AsyncClient, world: World) -> None:
    series, numbers = await _world_with_off_rule(client, world)
    url = f"{series_base(world)}{series['id']}/"
    meetings = f"/projects/{world.project.key}/meetings/"

    author = await get(client, world, "author", url)
    assert author.status_code == 200
    assert 'data-testid="series-off-rule"' in author.text
    assert "2 prepared meetings are off the schedule" in author.text
    for number in numbers:
        assert f'data-testid="off-rule-meeting" data-number="{number}"' in author.text
        assert f'href="{meetings}{number}/edit/"' in author.text
    assert 'data-testid="off-rule-delete"' not in author.text  # manage_meetings only
    # The kept meetings are marked where they show among the next meetings, too.
    assert author.text.count('data-testid="occurrence-off-rule"') == 2

    deleter = await get(client, world, "deleter", url)
    assert deleter.text.count('data-testid="off-rule-delete"') == 2

    member = await get(client, world, "member", url)
    assert 'data-testid="series-off-rule"' in member.text
    assert f'href="{meetings}{numbers[0]}/"' in member.text
    assert 'data-testid="off-rule-edit"' not in member.text
    assert 'data-testid="off-rule-delete"' not in member.text

    outsider = await get(client, world, "outsider", url)
    assert outsider.status_code == 404


async def test_no_notice_while_every_prepared_meeting_fits(client: AsyncClient, world: World) -> None:
    series = await make_series(client, world)
    await _prepare(client, world, series["id"], 0)
    page = await get(client, world, "author", f"{series_base(world)}{series['id']}/?notice=saved")
    assert 'data-testid="series-off-rule"' not in page.text
    assert 'data-testid="series-notice-off-rule"' not in page.text
    assert "Changes saved." in page.text


async def test_saving_the_form_says_how_many_fell_off(client: AsyncClient, world: World) -> None:
    series = await make_series(client, world)
    for n in (0, 1):
        await _prepare(client, world, series["id"], n)
    url = f"{series_base(world)}{series['id']}/"
    fresh = (await call(client, world, "author", "GET", f"{_api(world)}{series['id']}/")).json()
    resp = await post_form(
        client,
        world,
        "author",
        f"{url}edit/",
        [
            ("lock_version", str(fresh["lock_version"])),
            ("name", fresh["name"]),
            ("date", next_monday().isoformat()),
            ("start_time", "06:00"),
            ("duration_minutes", "60"),
            ("timezone", "Asia/Bangkok"),
            ("freq", "weekly"),
            ("interval", "1"),
            ("byday", "TU"),
            ("ends", "never"),
            ("visibility", "project"),
            ("enabled", "1"),
        ],
    )
    assert resp.status_code == 303, resp.text
    page = await get(client, world, "author", resp.headers["location"])
    assert 'data-testid="series-notice-off-rule"' in page.text
    assert re.search(r"2 prepared meetings no longer match the series(&#39;|')? schedule\.", page.text)
    assert 'href="#sp-series-off-rule"' in page.text


async def test_delete_from_the_notice(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    series, (first, second) = await _world_with_off_rule(client, world)
    url = f"{series_base(world)}{series['id']}/"

    refused = await post_form(client, world, "author", f"{url}meetings/{first}/delete/", {})
    assert refused.status_code == 403

    # A meeting with a transcript is not offered Delete and the route refuses it.
    await db_session.execute(
        update(Meeting)
        .where(Meeting.project_id == world.project.id, Meeting.number == second)
        .values(transcript_status="imported")
    )
    await db_session.commit()
    page = await get(client, world, "deleter", url)
    assert page.text.count('data-testid="off-rule-delete"') == 1
    kept = await post_form(client, world, "deleter", f"{url}meetings/{second}/delete/", {})
    assert kept.status_code == 303 and "error=not_deletable" in kept.headers["location"]

    deleted = await post_form(client, world, "deleter", f"{url}meetings/{first}/delete/", {})
    assert deleted.status_code == 303, deleted.text
    assert deleted.headers["location"].endswith("?notice=deleted#sp-series-off-rule")
    numbers = set(await db_session.scalars(select(Meeting.number).where(Meeting.project_id == world.project.id)))
    assert first not in numbers and second in numbers


async def test_delete_refuses_a_meeting_that_fits_or_is_not_of_the_series(client: AsyncClient, world: World) -> None:
    series = await make_series(client, world)
    fits = (await _prepare(client, world, series["id"], 0))["number"]
    url = f"{series_base(world)}{series['id']}/"
    on_rule = await post_form(client, world, "deleter", f"{url}meetings/{fits}/delete/", {})
    assert on_rule.status_code == 303 and "error=not_deletable" in on_rule.headers["location"]

    single = await call(
        client,
        world,
        "author",
        "POST",
        world.base,
        json={
            "title": "One-off review",
            "starts_at": f"{next_monday().isoformat()}T09:00:00",
            "timezone": "Asia/Bangkok",
        },
    )
    assert single.status_code == 201, single.text
    other = await post_form(client, world, "deleter", f"{url}meetings/{single.json()['number']}/delete/", {})
    assert other.status_code == 404


async def test_a_meeting_cannot_be_put_in_a_far_year(client: AsyncClient, world: World) -> None:
    series, (first, _second) = await _world_with_off_rule(client, world)
    meeting = (await call(client, world, "author", "GET", f"{world.base}{first}/")).json()
    far = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{world.base}{first}/",
        json={"lock_version": meeting["lock_version"], "starts_at": "9999-12-31T23:00:00", "ends_at": None},
    )
    assert far.status_code == 422, far.text
    # The series and its list still answer, with the meeting flagged as before.
    assert (await _off_rule(client, world, "author", series["id"]))[0] == first


async def test_delete_of_a_meeting_the_deleter_may_not_open_is_404(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    series, (first, _second) = await _world_with_off_rule(client, world)
    meeting = (await call(client, world, "author", "GET", f"{world.base}{first}/")).json()
    restricted = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{world.base}{first}/",
        json={"lock_version": meeting["lock_version"], "visibility": "participants"},
    )
    assert restricted.status_code == 200, restricted.text
    url = f"{series_base(world)}{series['id']}/"
    hidden = await post_form(client, world, "deleter", f"{url}meetings/{first}/delete/", {})
    assert hidden.status_code == 404
    kept = await db_session.scalar(
        select(Meeting.id).where(Meeting.project_id == world.project.id, Meeting.number == first)
    )
    assert kept is not None


async def test_a_stored_far_until_still_reads_and_a_request_with_one_is_refused(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    series, (first, _second) = await _world_with_off_rule(client, world)
    far = {"freq": "weekly", "interval": 1, "byday": ["TU"], "until": "9999-12-31T16:59:00+00:00"}
    # A row written before the year bound existed: reads keep working.
    await db_session.execute(update(MeetingSeries).where(MeetingSeries.id == series["id"]).values(recurrence=far))
    await db_session.commit()
    read = await call(client, world, "author", "GET", f"{_api(world)}{series['id']}/")
    assert read.status_code == 200, read.text
    assert read.json()["recurrence"]["until"].startswith("9999-12-31")
    assert read.json()["off_rule_meetings"][0] == first
    page = await get(client, world, "author", f"{series_base(world)}{series['id']}/")
    assert page.status_code == 200 and 'data-testid="series-off-rule"' in page.text
    listed = await call(client, world, "member", "GET", _api(world))
    assert listed.status_code == 200, listed.text

    # A request that sends such an end is refused.
    patched = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{_api(world)}{series['id']}/",
        json={
            "lock_version": read.json()["lock_version"],
            "recurrence": {"freq": "weekly", "byday": ["TU"], "until": "9999-12-31T23:59:00"},
        },
    )
    assert patched.status_code == 422, patched.text
    created = await call(
        client,
        world,
        "author",
        "POST",
        _api(world),
        json={
            "name": "Far end",
            "dtstart": f"{next_monday().isoformat()}T06:00:00",
            "timezone": "Asia/Bangkok",
            "recurrence": {"freq": "weekly", "byday": ["MO"], "until": "9999-12-31T23:59:00"},
        },
    )
    assert created.status_code == 422, created.text
