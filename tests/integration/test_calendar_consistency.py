"""The consistency journey: one date change, read fresh from every surface, for a Bangkok and a UTC reader.

The scenario is :mod:`tests.integration.scenario_world` (a chain of four issues, one of them private, a parent
with two children, an issue with only a due date). The change is made through the same preview and apply the
reschedule dialog calls; then each surface is read as a new request: the issue API, the agenda over REST, the
agenda page, the month grid, the ICS feed (parsed with ``icalendar``) and the timeline (endpoint and table).
Every reading is compared with the literal dates of the module in :mod:`tests.integration.scenario_world`,
never with another surface, and the "before" reading proves the change was visible (a surface that never
changed would fail there). The MCP agenda is read in the serial module ``test_calendar_consistency_mcp``.

Alex is in ``Asia/Bangkok`` and writes Thai; Priya is in UTC. Dates of issues are all-day: they must read the
same on every surface for both of them, whatever their zone.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.integration import scenario_surfaces as surf
from tests.integration.calendar_html import parse
from tests.integration.scenario_support import (  # noqa: F401
    disagreements,
    no_ai,
    preview_and_apply,
    read_everything,
    scenario_factory,
)
from tests.integration.scenario_world import AFTER, BEFORE, CHAIN, SECRET, Scenario, dec

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def sc(scenario_factory) -> Scenario:  # noqa: F811
    return await scenario_factory("SCN")


async def test_before_the_change_every_surface_shows_the_starting_dates(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario
) -> None:
    seen = await read_everything(client, db_session, sc.alex, sc)
    assert disagreements(seen, BEFORE) == {}


async def test_one_change_reads_the_same_on_every_surface_for_the_bangkok_user(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario
) -> None:
    before = await read_everything(client, db_session, sc.alex, sc)

    plan = await preview_and_apply(client, db_session, sc.alex, sc, "a", due="2026-12-02")

    # The plan the dialog showed: A as asked, each follower five days later, keeping its length.
    moves = {m["issue"]: (m["start_date"], m["due_date"]) for m in plan["moves"]}
    assert moves == {sc.key(name): (AFTER[name][0].isoformat(), AFTER[name][1].isoformat()) for name in CHAIN}
    seen = await read_everything(client, db_session, sc.alex, sc)

    assert disagreements(seen, AFTER) == {}
    # And it is a change: on no surface does any chain issue still read as it did before (the comparison above
    # would pass on a surface that never moved if the expected dates were also the old ones).
    for surface, got in seen.items():
        unchanged = [n for n in CHAIN if got.get(n) == before[surface].get(n)]
        assert unchanged == [], (surface, unchanged)


async def test_the_utc_reader_sees_the_same_dates_and_not_the_private_issue(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario
) -> None:
    await preview_and_apply(client, db_session, sc.alex, sc, "a", due="2026-12-02")

    seen = await read_everything(client, db_session, sc.priya, sc)

    assert disagreements(seen, AFTER, hidden=("c",)) == {}
    for surface, got in seen.items():
        assert "c" not in got, surface


async def test_each_surface_is_read_again_after_a_second_change(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario
) -> None:
    """A second change moves every surface again: nothing keeps the first answer."""
    await preview_and_apply(client, db_session, sc.alex, sc, "a", due="2026-12-02")
    first = await read_everything(client, db_session, sc.alex, sc)
    await preview_and_apply(client, db_session, sc.alex, sc, "a", due="2026-12-04")
    second = await read_everything(client, db_session, sc.alex, sc)

    expected = {
        **AFTER,
        "a": (AFTER["a"][0], dec(4)),
        "b": (dec(5), dec(7)),
        "c": (dec(10), dec(12)),
        "d": (dec(13), dec(15)),
    }
    assert disagreements(second, expected) == {}
    for surface in first:
        assert first[surface] != second[surface], surface


async def test_a_parents_derived_dates_follow_its_child_on_every_surface(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario
) -> None:
    await preview_and_apply(client, db_session, sc.alex, sc, "k2", due="2026-12-22")

    seen = await read_everything(client, db_session, sc.alex, sc)

    expected = {**BEFORE, "k2": (dec(17), dec(22)), "p": (dec(14), dec(22))}
    assert disagreements(seen, expected) == {}
    rows = {r["ref"]: r for r in (await surf.timeline_json(client, sc.alex, sc))["rows"]}
    assert rows[sc.key("p")]["derived"] is True
    assert rows[sc.key("k2")]["derived"] is False


# ---------------------------------------------------------------------------
# Markers: the same issue is "due after version" on the agenda, the calendar and the timeline
# ---------------------------------------------------------------------------


def _agenda_codes(body: dict[str, Any], sc: Scenario, name: str) -> set[str]:
    return {m["code"] for item in body["items"] if item["ref"] == sc.key(name) for m in item["markers"]}


def _html_codes(html: str, ref: str) -> set[str]:
    """The marker codes of every ``cal-item`` of *ref* in a page (list rows, day lists in templates included)."""
    codes: set[str] = set()
    for item in parse(html).find_all(data_testid="cal-item", data_ref=ref):
        codes |= {n.attrs["data-marker"] for n in item.iter() if "data-marker" in n.attrs}
    return codes


def _timeline_codes(body: dict[str, Any], sc: Scenario, name: str) -> set[str]:
    (row,) = [r for r in body["rows"] if r["ref"] == sc.key(name)]
    return {m["code"] for m in row["markers"]}


def _table_codes(html: str, ref: str) -> set[str]:
    (row,) = parse(html).find_all(data_testid="tl-row", data_ref=ref)
    return {n.attrs["data-marker"] for n in row.iter() if "data-marker" in n.attrs}


async def _markers(client: AsyncClient, sc: Scenario, user, name: str) -> dict[str, set[str]]:
    ref = sc.key(name)
    return {
        "agenda REST": _agenda_codes(await surf.agenda_json(client, user, sc), sc, name),
        "agenda page": _html_codes(await surf.agenda_page_html(client, user, sc), ref),
        "month view": _html_codes(await surf.month_html(client, user, sc), ref),
        "timeline REST": _timeline_codes(await surf.timeline_json(client, user, sc), sc, name),
        "timeline table": _table_codes(await surf.timeline_page_html(client, user, sc), ref),
    }


@pytest.mark.parametrize("who", ["alex", "priya"])
async def test_an_issue_pushed_past_the_version_date_is_marked_on_every_surface(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario, who: str
) -> None:
    reader = getattr(sc, who)
    for name in ("a", "b"):
        before = await _markers(client, sc, reader, name)
        assert all("due_after_version" not in codes for codes in before.values()), (name, before)

    await preview_and_apply(client, db_session, sc.alex, sc, "a", due="2026-12-02")

    for name in ("a", "b"):
        after = await _markers(client, sc, reader, name)
        assert all("due_after_version" in codes for codes in after.values()), (name, after)
    # D is in no version: nothing to be late for.
    assert all("due_after_version" not in codes for codes in (await _markers(client, sc, reader, "d")).values())


async def test_the_overdue_marker_follows_the_readers_zone_while_the_dates_do_not(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario
) -> None:
    """A is due 2 December. At 18:30Z it is still 2 December in UTC (due today) and already 3 December in Bangkok."""
    await preview_and_apply(client, db_session, sc.alex, sc, "a", due="2026-12-02")

    bangkok = await surf.agenda_json(client, sc.alex, sc)
    utc = await surf.agenda_json(client, sc.priya, sc)

    assert (bangkok["window"]["today"], utc["window"]["today"]) == ("2026-12-03", "2026-12-02")
    assert "overdue" in _agenda_codes(bangkok, sc, "a")
    assert "overdue" not in _agenda_codes(utc, sc, "a")
    assert surf.agenda_dates(bangkok, sc)["a"] == surf.agenda_dates(utc, sc)["a"] == AFTER["a"]


async def test_nothing_in_the_scenario_needs_an_ai_provider(sc: Scenario, db_session: AsyncSession) -> None:
    """No provider and no embedding model exist in the test database (and ``no_ai`` fails any call to one)."""
    from sqlalchemy import func, select

    from specivo.models.ai_provider import ProjectAiProvider
    from specivo.models.search import EmbeddingModel

    assert await db_session.scalar(select(func.count()).select_from(ProjectAiProvider)) == 0
    assert await db_session.scalar(select(func.count()).select_from(EmbeddingModel)) == 0
    assert SECRET  # the scenario module loads without any model
