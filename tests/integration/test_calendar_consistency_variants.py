"""Other ways the dates of the scenario change, each read from every surface for both readers.

The first journey (``test_calendar_consistency``) moves A's due date with the cascade in ``push`` mode. Here:

- ``shift`` mode (the timeline's "move followers by the same amount"): every follower moves by A's delta, earlier;
- "change only this issue" (a plain edit): the followers stay and the broken constraint shows as a marker on
  the agenda, the calendar and the timeline, for the reader who may see both ends of it, and for no one else;
- a due date cleared: the issue leaves every dated surface and appears in the timeline's unscheduled list;
- a private predecessor moved late by a plain edit: the broken constraint of D is Alex's to see, never Priya's.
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
    has_key,
    no_ai,
    read_everything,
    scenario_factory,
)
from tests.integration.scenario_world import BEFORE, SECRET, Scenario, dec, nov

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def sc(scenario_factory) -> Scenario:  # noqa: F811
    return await scenario_factory("VAR")


async def patch_issue(client: AsyncClient, sc: Scenario, name: str, **fields: Any) -> dict[str, Any]:
    """A plain edit by Alex ("change only this issue"), with the issue's current ``lock_version``."""
    current = (await client.get(f"/api/v1/issues/{sc.key(name)}/", headers=surf.bearer(sc.alex))).json()
    resp = await client.patch(
        f"/api/v1/issues/{sc.key(name)}/",
        json={**fields, "lock_version": current["lock_version"]},
        headers=surf.bearer(sc.alex),
    )
    assert resp.status_code == 200, resp.text
    body: dict[str, Any] = resp.json()
    return body


async def test_shift_mode_moves_every_follower_by_the_same_days_on_every_surface(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario
) -> None:
    """A's due date three days earlier: B, C and D move three days earlier too, whatever slack they had."""
    payload = {"changes": [{"issue": sc.key("a"), "due_date": "2026-11-24"}], "mode": "shift"}
    preview = await client.post("/api/v1/scheduling/preview/", json=payload, headers=surf.bearer(sc.alex))
    assert preview.status_code == 200, preview.text
    applied = await client.post(
        "/api/v1/scheduling/apply/",
        json={**payload, "plan_token": preview.json()["plan_token"]},
        headers=surf.bearer(sc.alex),
    )
    assert applied.status_code == 200, applied.text
    expected = {
        **BEFORE,
        "a": (nov(23), nov(24)),
        "b": (nov(25), nov(27)),
        "c": (nov(30), dec(2)),
        "d": (dec(3), dec(5)),
    }

    for reader, hidden in ((sc.alex, ()), (sc.priya, ("c",))):
        seen = await read_everything(client, db_session, reader, sc)
        assert disagreements(seen, expected, hidden=hidden) == {}, reader.login


async def test_a_plain_edit_leaves_the_followers_and_shows_the_conflict_on_every_surface(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario
) -> None:
    body = await patch_issue(client, sc, "a", due_date="2026-12-02")
    assert [(c["predecessor"], c["successor"]) for c in body["schedule_conflicts"]] == [(sc.key("a"), sc.key("b"))]
    expected = {**BEFORE, "a": (nov(23), dec(2))}

    for reader, hidden in ((sc.alex, ()), (sc.priya, ("c",))):
        seen = await read_everything(client, db_session, reader, sc)
        assert disagreements(seen, expected, hidden=hidden) == {}, reader.login
        agenda = await surf.agenda_json(client, reader, sc)
        marks = {
            (m["code"], m.get("ref")) for item in agenda["items"] if item["ref"] == sc.key("b") for m in item["markers"]
        }
        assert ("starts_before_predecessor_ends", sc.key("a")) in marks, reader.login
        html = await surf.agenda_page_html(client, reader, sc)
        badges = {
            n.attrs["data-marker"]
            for item in parse(html).find_all(data_testid="cal-item", data_ref=sc.key("b"))
            for n in item.iter()
            if "data-marker" in n.attrs
        }
        assert "starts_before_predecessor_ends" in badges, reader.login
        timeline = await surf.timeline_json(client, reader, sc)
        violated = {(d["from"], d["to"]) for d in timeline["dependencies"] if d["violated"]}
        assert violated == {(sc.key("a"), sc.key("b"))}, reader.login


async def test_clearing_a_due_date_takes_the_issue_off_every_dated_surface(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario
) -> None:
    before = await read_everything(client, db_session, sc.alex, sc)
    assert before["agenda REST"]["q"] == (None, dec(9))

    await patch_issue(client, sc, "q", due_date=None)

    expected = {**BEFORE, "q": (None, None)}
    for reader, hidden in ((sc.alex, ()), (sc.priya, ("c",))):
        seen = await read_everything(client, db_session, reader, sc)
        assert disagreements(seen, expected, hidden=hidden) == {}, reader.login
    timeline = await surf.timeline_json(client, sc.priya, sc)
    assert sc.key("q") in [u["ref"] for u in timeline["unscheduled"]]
    assert sc.key("q") not in [r["ref"] for r in timeline["rows"]]


async def test_a_broken_constraint_with_a_private_predecessor_is_alexs_to_see_not_priyas(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario
) -> None:
    """C (private) is edited to end on 20 December: D, due to start on 6 December, now starts before C ends."""
    body = await patch_issue(client, sc, "c", due_date="2026-12-20")
    assert [(c["predecessor"], c["successor"]) for c in body["schedule_conflicts"]] == [(sc.key("c"), sc.key("d"))]

    alex = await surf.agenda_json(client, sc.alex, sc)
    priya = await surf.agenda_json(client, sc.priya, sc)
    d_marks = {
        who: {m["code"] for item in agenda["items"] if item["ref"] == sc.key("d") for m in item["markers"]}
        for who, agenda in (("alex", alex), ("priya", priya))
    }
    assert "starts_before_predecessor_ends" in d_marks["alex"]
    assert "starts_before_predecessor_ends" not in d_marks["priya"]
    for reader in (sc.alex, sc.priya):
        bodies = {
            "agenda": (
                await client.get(
                    "/api/v1/agenda/",
                    params={"since": surf.SINCE, "until": surf.UNTIL, "scope": f"project:{sc.home.key}"},
                    headers=surf.bearer(reader),
                )
            ).text,
            "agenda page": await surf.agenda_page_html(client, reader, sc),
            "month": await surf.month_html(client, reader, sc),
            "timeline": (
                await client.get(
                    f"/api/v1/projects/{sc.home.key}/timeline/",
                    params={"since": surf.SINCE, "until": surf.UNTIL},
                    headers=surf.bearer(reader),
                )
            ).text,
            "timeline page": await surf.timeline_page_html(client, reader, sc),
            "ics": surf.ics_text_of(await surf.feed_calendar(db_session, client, reader, sc, "span")),
        }
        for name, text in bodies.items():
            named = has_key(text, sc.key("c")) or SECRET in text
            assert named == (reader is sc.alex), (name, reader.login)
    timeline = await surf.timeline_json(client, sc.priya, sc)
    assert [d for d in timeline["dependencies"] if d["violated"]] == []
