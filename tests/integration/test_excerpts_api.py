"""Excerpts over REST: one selection of passages in parts behind links, decisions and action items.

Covers the excerpt rules end to end: parts are sorted by time and merged when
they overlap or touch, an excerpt of another meeting is refused, one excerpt
shared by a link to an issue, a link to a page and a decision source is one
row whose change reaches every quote, transcript edits (split, merge,
delete) move the parts, an emptied part goes while the excerpt stays, an
emptied excerpt goes with its links and sources, and a reader who may not
open the meeting sees nothing of it. Driven as non-admin users with API keys
(``meeting_outcomes_world``).
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.excerpt import Excerpt, ExcerptPart
from specivo.models.decision import Decision
from specivo.models.meeting_action_item import MeetingActionItem
from specivo.models.member import Member, MemberRole
from specivo.models.passage_link import PassageLink
from specivo.services.permission_service import clear_role_cache
from specivo.services.wiki_service import WikiService
from tests.integration.meeting_outcomes_world import (
    add_item,
    build_outcomes_world,
    mark_decision,
    meeting,
)
from tests.integration.meeting_world import World, _role, add_issue, call
from tests.integration.passage_link_helpers import code, issue_quotes_path, link

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

CUES = (
    ("Alex Kim", "Good morning, everyone."),
    ("Nok Sriwan", "The supplier moved the delivery to March."),
    ("Alex Kim", "Then the launch moves too."),
    ("Nok Sriwan", "We keep the beta on schedule."),
    ("Alex Kim", "Lunch is at noon today."),
    ("Nok Sriwan", "Back to the launch: we tell the partners on Friday."),
    ("Alex Kim", "And the press note waits for the new date."),
    ("Nok Sriwan", "Agreed, thanks all."),
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_outcomes_world(db_session, "EXC")


async def _meeting(client: AsyncClient, world: World, *, restricted: bool = False) -> int:
    return await meeting(client, world, restricted=restricted, cues=CUES)


def _excerpts(world: World, number: int) -> str:
    return f"{world.base}{number}/excerpts/"


def _parts(out: dict) -> list[tuple[int, int | None]]:
    return [(p["from"], p["to"]) for p in out["parts"]]


async def _quote(client: AsyncClient, world: World, who: str, path: str) -> dict:
    resp = await call(client, world, who, "GET", path)
    assert resp.status_code == 200, resp.text
    [item] = resp.json()["items"]
    return item


async def _page(db: AsyncSession, world: World, title: str) -> tuple[str, str]:
    page, _content = await WikiService().create_page(db, world.project.id, title, "Notes", world.user("manager"))
    await db.commit()
    return (
        f"wiki:{world.project.key}/{page.slug}",
        f"/api/v1/projects/{world.project.key}/wiki/{page.slug}/meeting-quotes/",
    )


async def _delete_passage(client: AsyncClient, world: World, number: int, passage: int, status: int = 204) -> None:
    resp = await call(client, world, "author", "DELETE", f"{world.base}{number}/passages/{passage}/")
    assert resp.status_code == status, resp.text


async def _excerpt_rows(db: AsyncSession) -> int:
    return int(await db.scalar(select(func.count()).select_from(Excerpt)) or 0)


# ---------------------------------------------------------------------------
# Parts: order, merging, one meeting
# ---------------------------------------------------------------------------


async def test_two_ranges_are_one_quote_with_a_gap_and_any_order_gives_the_same_excerpt(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    issue = await add_issue(db_session, world, "Launch date")
    number = await _meeting(client, world)

    made = await link(
        client, world, "author", number, None, issue.display_key, parts=[{"from": 6, "to": 7}, {"from": 2, "to": 3}]
    )
    assert made.status_code == 201, made.text
    assert _parts(made.json()) == [(2, 3), (6, 7)]
    again = await link(
        client, world, "author", number, None, issue.display_key, parts=[{"from": 2, "to": 3}, {"from": 6, "to": 7}]
    )
    # The same parts in time order are the same excerpt: the link exists already.
    assert again.status_code == 422 and again.json()["errors"][0]["code"] == "link_exists"

    quote = (await call(client, world, "member", "GET", issue_quotes_path(issue.display_key))).json()["items"][0]
    assert [(p["from"], p["to"]) for p in quote["parts"]] == [(2, 3), (6, 7)]
    assert quote["text"] == (
        "The supplier moved the delivery to March. Then the launch moves too. … "
        "Back to the launch: we tell the partners on Friday. And the press note waits for the new date."
    )
    # Speaker and time per passage, in time order.
    passages = [(p["number"], p["speaker"], p["start_ms"]) for part in quote["parts"] for p in part["passages"]]
    assert [n for n, _s, _t in passages] == [2, 3, 6, 7]
    assert [t for _n, _s, t in passages] == [4000, 8000, 20000, 24000]
    assert quote["passage_number"] == 2 and quote["anchor"].endswith("#p2")


async def test_overlapping_and_touching_parts_are_merged(client: AsyncClient, world: World) -> None:
    number = await _meeting(client, world)
    overlapping = await call(
        client,
        world,
        "author",
        "POST",
        _excerpts(world, number),
        json={"parts": [{"from": 2, "to": 4}, {"from": 3, "to": 5}]},
    )
    assert overlapping.status_code == 201, overlapping.text
    assert _parts(overlapping.json()) == [(2, 5)]
    touching = await call(
        client, world, "author", "POST", _excerpts(world, number), json={"parts": [{"from": 6}, {"from": 4, "to": 5}]}
    )
    assert _parts(touching.json()) == [(4, 6)]
    # Words that end where the next part's words begin, in the same passage.
    spans = await call(
        client,
        world,
        "author",
        "POST",
        _excerpts(world, number),
        json={
            "parts": [
                {"from": 2, "start_offset": 0, "end_offset": 12},
                {"from": 2, "start_offset": 12, "end_offset": 20},
            ]
        },
    )
    out = spans.json()["parts"]
    assert [(p["from"], p["start_offset"], p["end_offset"]) for p in out] == [(2, 0, 20)]
    # Apart: two parts.
    apart = await call(
        client, world, "author", "POST", _excerpts(world, number), json={"parts": [{"from": 7}, {"from": 2}]}
    )
    assert _parts(apart.json()) == [(2, None), (7, None)]


async def test_an_excerpt_of_another_meeting_and_an_unknown_passage_are_refused(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    issue = await add_issue(db_session, world, "Launch date")
    first, second = await _meeting(client, world), await _meeting(client, world)
    other = (
        await call(client, world, "author", "POST", _excerpts(world, second), json={"parts": [{"from": 2}]})
    ).json()

    resp = await link(client, world, "author", first, None, issue.display_key, excerpt_id=other["id"])
    assert resp.status_code == 404
    assert (await call(client, world, "author", "GET", f"{_excerpts(world, first)}{other['id']}/")).status_code == 404
    assert (await mark_decision(client, world, "author", first, None, excerpt_id=other["id"])).status_code == 404
    assert (await add_item(client, world, "author", first, excerpt_id=other["id"])).status_code == 404
    missing = await call(client, world, "author", "POST", _excerpts(world, first), json={"parts": [{"from": 99}]})
    assert missing.status_code == 404
    # A selection given twice (a passage and an excerpt) is refused before the excerpt is looked up.
    both = await link(
        client, world, "author", first, None, issue.display_key, parts=[{"from": 2}], excerpt_id=other["id"]
    )
    assert both.status_code == 422, both.text
    assert await db_session.scalar(select(func.count()).select_from(PassageLink)) == 0


# ---------------------------------------------------------------------------
# One excerpt, many citations
# ---------------------------------------------------------------------------


async def test_one_excerpt_behind_an_issue_a_page_and_a_decision_changes_all_three(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    issue = await add_issue(db_session, world, "Launch date")
    page_ref, page_quotes = await _page(db_session, world, "Launch notes")
    number = await _meeting(client, world)
    made = await call(
        client, world, "author", "POST", _excerpts(world, number), json={"title": "Launch", "parts": [{"from": 2}]}
    )
    excerpt_id = made.json()["id"]

    assert (
        await link(client, world, "author", number, None, issue.display_key, excerpt_id=excerpt_id)
    ).status_code == 201
    assert (await link(client, world, "author", number, None, page_ref, excerpt_id=excerpt_id)).status_code == 201
    decided = await mark_decision(client, world, "author", number, None, excerpt_id=excerpt_id)
    assert decided.status_code == 201, decided.text
    assert decided.json()["source"]["excerpt_id"] == excerpt_id
    assert await _excerpt_rows(db_session) == 1

    changed = await call(
        client,
        world,
        "author",
        "PATCH",
        f"{_excerpts(world, number)}{excerpt_id}/",
        json={"parts": [{"from": 6}, {"from": 3}]},
    )
    assert changed.status_code == 200, changed.text
    for path in (issue_quotes_path(issue.display_key), page_quotes):
        quote = await _quote(client, world, "member", path)
        assert [(p["from"], p["to"]) for p in quote["parts"]] == [(3, None), (6, None)]
    decision = await call(
        client, world, "member", "GET", f"/api/v1/projects/{world.project.key}/decisions/{decided.json()['number']}/"
    )
    assert decision.json()["source"]["passage_number"] == 3
    assert [(p["from"], p["to"]) for p in decision.json()["source"]["parts"]] == [(3, None), (6, None)]

    # A referenced excerpt is not deleted; changing its parts needs the rights to change its quotes.
    gone = await call(client, world, "author", "DELETE", f"{_excerpts(world, number)}{excerpt_id}/")
    assert gone.status_code == 409 and code(gone) == "excerpt_in_use"
    refused = await call(
        client,
        world,
        "meeting_only",
        "PATCH",
        f"{_excerpts(world, number)}{excerpt_id}/",
        json={"parts": [{"from": 4}]},
    )
    assert refused.status_code == 403 and code(refused) == "excerpt_links_not_changeable"
    titled = await call(
        client,
        world,
        "meeting_only",
        "PATCH",
        f"{_excerpts(world, number)}{excerpt_id}/",
        json={"title": "Launch date"},
    )
    assert titled.status_code == 200 and titled.json()["title"] == "Launch date"


async def test_an_unreferenced_excerpt_is_deleted(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    number = await _meeting(client, world)
    made = (await call(client, world, "author", "POST", _excerpts(world, number), json={"parts": [{"from": 2}]})).json()
    listed = (await call(client, world, "member", "GET", _excerpts(world, number))).json()
    assert [e["id"] for e in listed["items"]] == [made["id"]] and listed["total_count"] == 1
    assert (
        await call(client, world, "author", "DELETE", f"{_excerpts(world, number)}{made['id']}/")
    ).status_code == 204
    assert await _excerpt_rows(db_session) == 0


# ---------------------------------------------------------------------------
# Transcript edits
# ---------------------------------------------------------------------------


async def test_deleting_one_part_keeps_the_other_and_deleting_all_removes_the_excerpt(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world)
    decided = await mark_decision(client, world, "author", number, None, parts=[{"from": 2, "to": 3}, {"from": 6}])
    item = await add_item(client, world, "author", number, excerpt_id=decided.json()["source"]["excerpt_id"])
    assert item.status_code == 201, item.text
    excerpt_id = decided.json()["source"]["excerpt_id"]

    await _delete_passage(client, world, number, 6)
    parts = list(await db_session.scalars(select(ExcerptPart).where(ExcerptPart.excerpt_id == excerpt_id)))
    assert [(p.passage_number, p.end_passage_number) for p in parts] == [(2, 3)]
    # A passage inside or at the end of a range: the range closes up.
    await _delete_passage(client, world, number, 3)
    db_session.expire_all()
    await db_session.refresh(world.project)
    parts = list(await db_session.scalars(select(ExcerptPart).where(ExcerptPart.excerpt_id == excerpt_id)))
    assert [(p.passage_number, p.end_passage_number) for p in parts] == [(2, None)]

    await _delete_passage(client, world, number, 2)
    assert await _excerpt_rows(db_session) == 0
    db_session.expire_all()
    await db_session.refresh(world.project)
    decision = await db_session.scalar(
        select(Decision).where(Decision.project_id == world.project.id, Decision.number == decided.json()["number"])
    )
    assert decision is not None and decision.source_excerpt_id is None and decision.source_meeting_id is not None
    stored_item = await db_session.get(MeetingActionItem, item.json()["id"])
    assert stored_item is not None and stored_item.excerpt_id is None


async def test_parts_keep_their_words_through_a_merge_and_a_split_and_touching_parts_become_one(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    issue = await add_issue(db_session, world, "Launch date")
    number = await _meeting(client, world)
    made = await link(client, world, "author", number, None, issue.display_key, parts=[{"from": 2}, {"from": 4}])
    assert _parts(made.json()) == [(2, None), (4, None)]
    # Merge p3 into p2: the part keeps quoting p2's own words, not the words merged in.
    merged = await call(
        client, world, "author", "POST", f"{world.base}{number}/passages/2/merge/", json={"force": True}
    )
    assert merged.status_code == 200, merged.text
    quote = await _quote(client, world, "member", issue_quotes_path(issue.display_key))
    assert [(p["from"], p["to"]) for p in quote["parts"]] == [(2, None), (4, None)]
    assert quote["text"] == f"{CUES[1][1]} … {CUES[3][1]}"
    # Split p2 back where it was merged: the part stays on the first half, and the quote does not change.
    split = await call(
        client, world, "author", "POST", f"{world.base}{number}/passages/2/split/", json={"at": len(CUES[1][1]) + 1}
    )
    assert split.status_code == 200, split.text
    between = split.json()["passages"][1]["number"]
    quote = await _quote(client, world, "member", issue_quotes_path(issue.display_key))
    assert [(p["from"], p["to"]) for p in quote["parts"]] == [(2, None), (4, None)]
    assert quote["text"] == f"{CUES[1][1]} … {CUES[3][1]}"
    # Delete the passage between them: the parts touch and become one range.
    await _delete_passage(client, world, number, between)
    quote = await _quote(client, world, "member", issue_quotes_path(issue.display_key))
    assert [(p["from"], p["to"]) for p in quote["parts"]] == [(2, 4)]
    assert quote["text"] == f"{CUES[1][1]} {CUES[3][1]}"


# ---------------------------------------------------------------------------
# Visibility
# ---------------------------------------------------------------------------


async def test_a_reader_who_may_not_open_the_meeting_sees_no_excerpt_part_quote_or_count(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    issue = await add_issue(db_session, world, "Launch date")
    number = await _meeting(client, world, restricted=True)
    made = await link(client, world, "author", number, None, issue.display_key, parts=[{"from": 2}, {"from": 6}])
    assert made.status_code == 201, made.text
    decided = await mark_decision(client, world, "author", number, None, excerpt_id=made.json()["excerpt_id"])
    assert decided.status_code == 201, decided.text

    for path in (_excerpts(world, number), f"{_excerpts(world, number)}{made.json()['excerpt_id']}/"):
        resp = await call(client, world, "member", "GET", path)
        assert resp.status_code == 404 and "supplier" not in resp.text
    quotes = (await call(client, world, "member", "GET", issue_quotes_path(issue.display_key))).json()
    assert quotes["items"] == [] and quotes["total_count"] == 0
    decision = await call(
        client, world, "member", "GET", f"/api/v1/projects/{world.project.key}/decisions/{decided.json()['number']}/"
    )
    assert decision.status_code == 200 and decision.json()["source"] is None
    # The participant sees all of it.
    own = (await call(client, world, "author", "GET", issue_quotes_path(issue.display_key))).json()
    assert own["total_count"] == 1 and len(own["items"][0]["parts"]) == 2


async def test_an_agent_for_a_person_who_may_not_open_the_meeting_makes_no_excerpt(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world, restricted=True)
    # ``agent`` is a participant itself, but works for ``member``, who is not.
    resp = await call(client, world, "agent", "POST", _excerpts(world, number), json={"parts": [{"from": 2}]})
    assert resp.status_code == 404
    # An agent working for a person who may open the meeting (and may open it itself) makes one.
    opened = await _meeting(client, world)
    made = await call(
        client, world, "agent_for_author", "POST", _excerpts(world, opened), json={"parts": [{"from": 2}]}
    )
    assert made.status_code == 201, made.text
    assert made.json()["on_behalf_of"]["login"] == world.user("author").login
    assert await _excerpt_rows(db_session) == 1


async def test_an_excerpt_cited_only_by_hidden_uses_is_not_shown_nor_citable(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    secret = await add_issue(db_session, world, "Acquisition", private_by="manager")
    await db_session.commit()
    number = await _meeting(client, world)
    made = await link(client, world, "manager", number, None, secret.display_key, parts=[{"from": 2}])
    assert made.status_code == 201, made.text
    hidden = made.json()["excerpt_id"]
    shown = await call(client, world, "author", "POST", _excerpts(world, number), json={"parts": [{"from": 5}]})
    assert shown.status_code == 201, shown.text

    # ``author`` may not see the private issue: its excerpt is neither listed, nor read, nor cited.
    listed = (await call(client, world, "author", "GET", _excerpts(world, number))).json()
    assert [e["id"] for e in listed["items"]] == [shown.json()["id"]] and listed["total_count"] == 1
    assert (await call(client, world, "author", "GET", f"{_excerpts(world, number)}{hidden}/")).status_code == 404
    issue = await add_issue(db_session, world, "Launch date")
    await db_session.commit()
    cited = await link(client, world, "author", number, None, issue.display_key, excerpt_id=hidden)
    assert cited.status_code == 404
    # Nor changed or deleted: the answers match a missing excerpt, so they say nothing about the hidden use.
    url = f"{_excerpts(world, number)}{hidden}/"
    missing = f"{_excerpts(world, number)}999999/"
    for method, body in (("PATCH", {"title": "Renamed"}), ("PATCH", {"parts": [{"from": 3}]}), ("DELETE", None)):
        kwargs = {"json": body} if body is not None else {}
        hidden_resp = await call(client, world, "author", method, url, **kwargs)
        missing_resp = await call(client, world, "author", method, missing, **kwargs)
        assert hidden_resp.status_code == missing_resp.status_code == 404, (method, body, hidden_resp.text)
        assert hidden_resp.json() == missing_resp.json()
    # Whoever sees the issue sees the excerpt.
    own = (await call(client, world, "manager", "GET", _excerpts(world, number))).json()
    assert {e["id"] for e in own["items"]} == {hidden, shown.json()["id"]}


async def test_an_agent_knows_an_excerpt_only_when_its_person_may(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """The private issue is assigned to ``agent_for_author``: the agent sees it, ``author`` does not."""
    secret = await add_issue(db_session, world, "Acquisition", private_by="manager")
    secret.assigned_to_id = world.user("agent_for_author").id
    await db_session.commit()
    number = await _meeting(client, world)
    made = await link(client, world, "manager", number, None, secret.display_key, parts=[{"from": 2}])
    assert made.status_code == 201, made.text
    hidden = made.json()["excerpt_id"]

    listed = (await call(client, world, "agent_for_author", "GET", _excerpts(world, number))).json()
    assert hidden not in [e["id"] for e in listed["items"]]
    url = f"{_excerpts(world, number)}{hidden}/"
    assert (await call(client, world, "agent_for_author", "GET", url)).status_code == 404
    for method, body in (("PATCH", {"title": "Renamed"}), ("DELETE", None)):
        kwargs = {"json": body} if body is not None else {}
        assert (await call(client, world, "agent_for_author", method, url, **kwargs)).status_code == 404
    issue = await add_issue(db_session, world, "Launch date")
    await db_session.commit()
    cited = await link(client, world, "agent_for_author", number, None, issue.display_key, excerpt_id=hidden)
    assert cited.status_code == 404
    stored = await db_session.get(Excerpt, hidden, populate_existing=True)
    assert stored is not None and stored.title != "Renamed"


async def test_citing_an_existing_excerpt_takes_manage_meetings(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    decider = await _role(db_session, "EXC Decider", ["view_issues", "view_meetings", "manage_decisions"])
    member = await db_session.scalar(
        select(Member).where(Member.project_id == world.project.id, Member.user_id == world.user("participant").id)
    )
    assert member is not None
    db_session.add(MemberRole(member_id=member.id, role_id=decider.id))
    await db_session.commit()
    clear_role_cache(db_session)
    number = await _meeting(client, world)
    made = await call(client, world, "author", "POST", _excerpts(world, number), json={"parts": [{"from": 2}]})
    assert made.status_code == 201, made.text

    # A decision of the excerpt would hold it against those who manage the meeting: refused.
    held = await mark_decision(client, world, "participant", number, None, excerpt_id=made.json()["id"])
    assert held.status_code == 403, held.text
    # Parts given inline make the decider's own excerpt.
    own = await mark_decision(client, world, "participant", number, None, parts=[{"from": 2}])
    assert own.status_code == 201, own.text
    assert own.json()["source"]["excerpt_id"] != made.json()["id"]
