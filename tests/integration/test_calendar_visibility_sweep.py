"""The visibility sweep: what the UTC reader, who may not see the private issue, gets from every surface.

The private issue C sits in the middle of the chain (B precedes C precedes D). Two more private issues are
added here: one with no dates (the timeline's "unscheduled" list) and one with only a due date (the agenda).
For each surface, the body is searched for each private issue's key and title: the check is on the text of the
answer, never on a status code (a 200 with the title in it is the leak the check is for).

Each surface is read twice: by Alex, who may see the private issues, as a positive control (a sweep that never
finds the secret in the reader who may see it would pass on a surface that shows nothing at all), and by
Priya, who may not. The MCP agenda is swept in the serial module ``test_calendar_consistency_mcp``.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.user import User
from tests.integration import scenario_surfaces as surf
from tests.integration.scenario_support import no_ai, scenario_factory  # noqa: F401
from tests.integration.scenario_world import BEFORE, SECRET, Scenario, dec, issue

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

LOOSE_TITLE = "Sealed vendor contract"
DUE_TITLE = "Confidential payroll run"


@pytest.fixture
async def sc(scenario_factory, db_session: AsyncSession) -> Scenario:  # noqa: F811
    sc: Scenario = await scenario_factory("SWP")
    sc.add("loose_private", await issue(db_session, sc, LOOSE_TITLE, None, None, assignee=sc.alex, private=True))
    sc.add("due_private", await issue(db_session, sc, DUE_TITLE, None, dec(12), assignee=sc.alex, private=True))
    return sc


def secrets_of(sc: Scenario) -> dict[str, str]:
    """The keys and titles Priya must never read, by scenario name."""
    return {name: sc.key(name) for name in ("c", "loose_private", "due_private")}


TITLES = {"c": SECRET, "loose_private": LOOSE_TITLE, "due_private": DUE_TITLE}


def leaks(text: str, sc: Scenario) -> list[str]:
    """The private issues' keys and titles found in *text* (keys as whole words: DBG-1 is not in DBG-10)."""
    found = []
    for name, key in secrets_of(sc).items():
        if re.search(rf"(?<![\w-]){re.escape(key)}(?![\w])", text):
            found.append(key)
        if TITLES[name].lower() in text.lower():
            found.append(TITLES[name])
    return found


async def _text(resp) -> str:
    assert resp.status_code == 200, (str(resp.url), resp.status_code, resp.text[:300])
    return resp.text


async def read_bodies(client: AsyncClient, db: AsyncSession, user: User, sc: Scenario) -> dict[str, str]:
    """The raw text of every surface for *user*: REST bodies, page HTML (also the htmx body), feeds, plans."""
    headers = surf.bearer(user)
    cookies = surf.cookie(user)
    home = surf.project_calendar_url(sc)
    bodies: dict[str, str] = {}
    for scope in (f"project:{sc.home.key}", "me", f"user:{sc.alex.login}"):
        for kinds in (None, "issue_span,issue_due,issue_start,version,sprint,recurring"):
            params: dict[str, Any] = {"since": surf.SINCE, "until": surf.UNTIL, "scope": scope}
            if kinds:
                params["kinds"] = kinds
            bodies[f"agenda {scope} {kinds}"] = await _text(
                await client.get("/api/v1/agenda/", params=params, headers=headers)
            )
    bodies["agenda default window"] = await _text(
        await client.get("/api/v1/agenda/", params={"scope": f"project:{sc.home.key}"}, headers=headers)
    )
    for name, params in {
        "calendar agenda": {"date": "2026-11-20", "days": 56},
        "calendar agenda from alex": {"date": "2026-11-20", "days": 56, "assignee": sc.alex.login},
        "calendar month": {"view": "month", "date": "2026-12-01"},
        "calendar week": {"view": "week", "date": "2026-12-03"},
        "calendar week of the due date": {"view": "week", "date": "2026-12-12"},
    }.items():
        bodies[name] = await _text(await client.get(home, params=params, cookies=cookies))
    bodies["calendar htmx body"] = await _text(
        await client.get(
            home,
            params={"view": "month", "date": "2026-12-01"},
            cookies=cookies,
            headers={"HX-Request": "true", "HX-Target": "sp-calendar"},
        )
    )
    bodies["my calendar"] = await _text(await client.get("/calendar/", params={"view": "month"}, cookies=cookies))
    for span in ("due", "span"):
        bodies[f"ics {span}"] = surf.ics_text_of(await surf.feed_calendar(db, client, user, sc, span))
    for params in ({}, {"group": "parent"}, {"group": "assignee"}, {"group": "none"}, {"status": "all"}):
        bodies[f"timeline {params}"] = await _text(
            await client.get(
                f"/api/v1/projects/{sc.home.key}/timeline/",
                params={"since": surf.SINCE, "until": surf.UNTIL, **params},
                headers=headers,
            )
        )
    bodies["timeline page"] = await surf.timeline_page_html(client, user, sc)
    return bodies


async def test_the_reader_who_may_see_the_private_issues_finds_them_on_every_surface(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario
) -> None:
    """The positive control: where Priya's sweep finds nothing, Alex's finds the secret."""
    bodies = await read_bodies(client, db_session, sc.alex, sc)
    c_key = sc.key("c")
    scheduled_or_listed = {name: text for name, text in bodies.items() if not name.startswith("my calendar")}
    missing = [
        name
        for name, text in scheduled_or_listed.items()
        # The week of 12 December and the span-less views only hold the due-only issue.
        if not leaks(text, sc)
    ]
    assert missing == []
    for name in ("calendar month", "ics due", "ics span", "timeline page", "timeline {}"):
        assert c_key in bodies[name] and SECRET in bodies[name], name
    assert sc.key("loose_private") in bodies["timeline {}"]  # the unscheduled list
    assert DUE_TITLE in bodies["ics due"]


async def test_the_reader_who_may_not_sees_no_key_and_no_title_anywhere(
    client: AsyncClient, db_session: AsyncSession, sc: Scenario
) -> None:
    bodies = await read_bodies(client, db_session, sc.priya, sc)

    found = {name: leaks(text, sc) for name, text in bodies.items() if leaks(text, sc)}
    assert found == {}
    # The sweep read real, non-empty answers: the visible neighbours are there.
    for name in ("calendar month", "ics due", "timeline page"):
        assert sc.key("b") in bodies[name] and sc.key("d") in bodies[name], name


async def test_the_timeline_lists_no_dependency_with_a_hidden_end_and_no_hidden_unscheduled_issue(
    client: AsyncClient, sc: Scenario
) -> None:
    alex = await surf.timeline_json(client, sc.alex, sc)
    priya = await surf.timeline_json(client, sc.priya, sc)

    assert {(d["from"], d["to"]) for d in alex["dependencies"]} == {
        (sc.key("a"), sc.key("b")),
        (sc.key("b"), sc.key("c")),
        (sc.key("c"), sc.key("d")),
    }
    # B precedes C precedes D: both edges touch the hidden issue, so neither is drawn; nor is A-B changed.
    assert {(d["from"], d["to"]) for d in priya["dependencies"]} == {(sc.key("a"), sc.key("b"))}
    assert sc.key("loose_private") in [u["ref"] for u in alex["unscheduled"]]
    assert [u["ref"] for u in priya["unscheduled"]] == []
    assert sc.key("c") not in [r["ref"] for r in priya["rows"]]
    for row in priya["rows"]:
        assert all(m["ref"] != sc.key("c") for m in row["markers"]), row["ref"]


async def test_a_plan_through_a_hidden_issue_counts_it_and_never_names_it(client: AsyncClient, sc: Scenario) -> None:
    payload = {"changes": [{"issue": sc.key("a"), "due_date": "2026-12-02"}], "mode": "push"}
    headers = surf.bearer(sc.priya)

    preview = await client.post("/api/v1/scheduling/preview/", json=payload, headers=headers)

    assert preview.status_code == 200, preview.text
    plan = preview.json()
    assert (plan["hidden_blocked"], plan["applicable"]) == (1, False)
    assert {m["issue"] for m in plan["moves"]} >= {sc.key("a"), sc.key("b")}
    assert sc.key("c") not in {m["issue"] for m in plan["moves"]}
    assert leaks(preview.text, sc) == []
    # Applying is refused as a whole, with the same count and no name.
    applied = await client.post(
        "/api/v1/scheduling/apply/", json={**payload, "plan_token": plan["plan_token"]}, headers=headers
    )
    assert applied.status_code == 403, applied.text
    (error,) = applied.json()["errors"]
    assert (error["code"], error["details"]["hidden_blocked"]) == ("cascade_blocked", 1)
    assert leaks(applied.text, sc) == []
    # Nothing moved: a refused plan writes nothing, whoever reads next.
    assert (await surf.issue_api(client, sc.alex, sc))["a"] == BEFORE["a"]


async def test_the_hidden_issue_itself_is_a_404_without_its_title_and_its_neighbours_do_not_name_it(
    client: AsyncClient, sc: Scenario
) -> None:
    headers = surf.bearer(sc.priya)

    direct = await client.get(f"/api/v1/issues/{sc.key('c')}/", headers=headers)
    absent = await client.get(f"/api/v1/issues/{sc.home.key}-9999/", headers=headers)
    assert direct.status_code == absent.status_code == 404
    # The answer repeats the key that was asked for and nothing else: it reads like an issue that does not exist.
    assert direct.text.replace(sc.key("c"), "KEY") == absent.text.replace(f"{sc.home.key}-9999", "KEY")
    assert SECRET not in direct.text
    previewed = await client.post(
        "/api/v1/scheduling/preview/",
        json={"changes": [{"issue": sc.key("c"), "due_date": "2026-12-09"}], "mode": "push"},
        headers=headers,
    )
    assert previewed.status_code == 404
    assert SECRET not in previewed.text
    for name in ("b", "d"):
        relations = await client.get(f"/api/v1/issues/{sc.key(name)}/relations/", headers=headers)
        assert relations.status_code == 200
        assert leaks(relations.text, sc) == [], name
        issue_body = await client.get(f"/api/v1/issues/{sc.key(name)}/", headers=headers)
        assert leaks(issue_body.text, sc) == [], name
