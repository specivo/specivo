"""Meetings in the link graph, the context pack and who-knows, for readers who may open them and for those who may not.

A restricted meeting (participants: ``author``, ``participant``, ``agent``)
discussed an issue through a passage link and decided something there. The
readers:

- ``participant``: a participant; sees the meeting everywhere;
- ``member``: may see the project's meetings (``view_meetings``), not this one;
- ``agent``: a participant itself, but it works for ``member``, who is not one.

Every "absent" check looks at the whole response body for the meeting's
title, the quoted words and the meeting's ref, not only at the node list: a
quote on an edge, a who-knows evidence row or an ``omitted`` count would leak
the meeting as surely as a node.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.project import Project
from specivo.services import acting_principal
from specivo.services.entity_link_query import find_path
from specivo.services.entity_link_service import resolve_root
from tests.integration.meeting_outcomes_world import SECRET, build_outcomes_world, mark_decision, meeting
from tests.integration.meeting_world import World, add_issue, call
from tests.integration.passage_link_helpers import link, session_headers

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: The words of passage 2 of the world's transcript (``CUES``).
PHRASE = "We go with the hosted export for the first release."
SPEAKER = "Nok Sriwan"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_outcomes_world(db_session, "MLG")


async def _links(client: AsyncClient, w: World, who: str, ref: str, **params: Any) -> Response:
    return await call(client, w, who, "GET", "/api/v1/links/", params={"ref": ref, **params})


def _hidden(resp: Response, number: int, w: World) -> None:
    for text in (SECRET, PHRASE, SPEAKER, f"meeting:{w.project.key}/{number}", "discussed_in", "Harbour"):
        assert text not in resp.text, (text, resp.text)


async def _discussed(client: AsyncClient, w: World, db: AsyncSession) -> tuple[str, int]:
    """An issue discussed (passages 2 and 4) in the restricted meeting; its ref and the meeting's number."""
    issue = await add_issue(db, w, "Export plan")
    ref = f"{w.project.key}-{issue.sequence_number}"
    number = await meeting(client, w, restricted=True)
    resp = await link(client, w, "author", number, None, ref, parts=[{"from": 2}, {"from": 4}])
    assert resp.status_code == 201, resp.text
    return ref, number


async def test_an_issue_shows_the_meeting_that_discussed_it_with_its_excerpt_to_a_participant(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    ref, number = await _discussed(client, world, db_session)
    meeting_ref = f"meeting:{world.project.key}/{number}"
    resp = await _links(client, world, "participant", ref)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    edges = [e for e in body["edges"] if e["kind"] == "discussed_in"]
    assert len(edges) == 1, body
    edge = edges[0]
    assert (edge["source"], edge["target"], edge["label"]) == (ref, meeting_ref, "discussed")
    assert edge["anchor"] == f"{meeting_ref}#p2"
    assert edge["excerpt"] == "p2, p4"
    assert PHRASE in edge["quote"] and " … " in edge["quote"]
    assert edge["id"].startswith("passage_link:") and edge["provenance"]["origin"] == "agent"
    node = next(n for n in body["nodes"] if n["ref"] == meeting_ref)
    assert (node["type"], node["title"]) == ("meeting", SECRET)
    assert node["date"].startswith("2026-12-03")


async def test_a_reader_who_may_not_open_the_meeting_gets_no_node_edge_or_quote(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    ref, number = await _discussed(client, world, db_session)
    for who in ("member", "agent"):
        resp = await _links(client, world, who, ref, depth=2)
        assert resp.status_code == 200, (who, resp.text)
        _hidden(resp, number, world)
        assert resp.json()["truncated"] is False
        root = await _links(client, world, who, f"meeting:{world.project.key}/{number}")
        # The 404 of a missing meeting, which names only the caller's own ref.
        assert root.status_code == 404, (who, root.text)
        for text in (SECRET, PHRASE, SPEAKER):
            assert text not in root.text


async def test_a_meeting_root_lists_issues_decisions_and_its_version(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    version = await call(
        client, world, "manager", "POST", f"/api/v1/projects/{world.project.key}/versions/", json={"name": "2.0"}
    )
    assert version.status_code == 201, version.text
    issue = await add_issue(db_session, world, "Rollout")
    ref = f"{world.project.key}-{issue.sequence_number}"
    number = await meeting(client, world, restricted=True, fixed_version_id=version.json()["id"])
    meeting_ref = f"meeting:{world.project.key}/{number}"
    # A link of the meeting itself (no excerpt) and a decision sourced from passage 2.
    made = await call(client, world, "author", "POST", f"{world.base}{number}/links/", json={"target": ref})
    assert made.status_code == 201, made.text
    decided = await mark_decision(client, world, "author", number, 2)
    assert decided.status_code == 201, decided.text

    resp = await _links(client, world, "participant", meeting_ref, kinds="discussed_in,decided_in,held_for")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["root"]["ref"] == meeting_ref
    kinds = {(e["kind"], e["source"], e["target"]) for e in body["edges"]}
    assert ("discussed_in", ref, meeting_ref) in kinds
    assert ("held_for", meeting_ref, f"version:{world.project.key}/2.0") in kinds
    decision = next(e for e in body["edges"] if e["kind"] == "decided_in")
    assert decision["target"] == meeting_ref and decision["anchor"] == f"{meeting_ref}#p2"
    assert PHRASE in decision["quote"]
    plain = next(e for e in body["edges"] if e["kind"] == "discussed_in")
    assert plain["id"].startswith("meeting_link:") and "quote" not in plain


async def test_as_of_before_the_meeting_leaves_the_edge_out(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    ref, number = await _discussed(client, world, db_session)
    before = await _links(client, world, "participant", ref, as_of="2026-12-01")
    assert before.status_code == 200, before.text
    _hidden(before, number, world)
    # The issue itself was made today: an as_of after the meeting but before today has no issue yet.
    after = await _links(client, world, "participant", ref, since="2026-12-01")
    assert any(e["kind"] == "discussed_in" for e in after.json()["edges"]), after.text


async def test_a_path_goes_through_a_meeting_only_for_a_reader_who_may_open_it(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    ref, number = await _discussed(client, world, db_session)
    other = await add_issue(db_session, world, "Partner sample")
    other_ref = f"{world.project.key}-{other.sequence_number}"
    assert (await link(client, world, "author", number, 3, other_ref)).status_code == 201

    participant = world.user("participant")
    start = await resolve_root(db_session, participant, ref)
    goal = await resolve_root(db_session, participant, other_ref)
    found = await find_path(db_session, participant, start, goal)
    assert found.nodes is not None, found.reason
    assert [n.ref for n in found.nodes][1] == f"meeting:{world.project.key}/{number}"

    for who in ("member", "agent"):
        reader = world.user(who)
        # The agent reads as an API key request would: bound by the person it works for.
        with acting_principal.as_account(reader):
            blocked = await find_path(db_session, reader, start, goal)
        assert blocked.nodes is None, (who, blocked.as_dict())
        assert blocked.reason == "no_path_within_4_hops", (who, blocked.reason)
        assert SECRET not in str(blocked.as_dict())
        assert f"meeting:{world.project.key}/{number}" not in str(blocked.as_dict())


async def test_the_context_pack_quotes_the_meeting_only_for_a_participant(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    ref, number = await _discussed(client, world, db_session)
    resp = await call(client, world, "participant", "GET", "/api/v1/context-pack/", params={"ref": ref})
    assert resp.status_code == 200, resp.text
    passages = next(s for s in resp.json()["sections"] if s["name"] == "passages")
    assert len(passages["items"]) == 1 and passages["omitted"] == 0, passages
    item = passages["items"][0]
    assert item["ref"] == f"meeting:{world.project.key}/{number}#p2"
    assert item["title"] == SECRET and item["why"] == ["discussed_in:discussed"]
    assert SPEAKER in item["excerpt"] and "2026-12-03" in item["excerpt"] and "00:00:04" in item["excerpt"]
    assert item["citation"]["excerpt"] == "p2, p4" and item["citation"]["speaker"] == SPEAKER
    assert item["citation"]["verified"] is False
    # 0.7 (a passage) x the link's confidence (at most 1) x 0.9 (unverified transcript) x recency (at most 1).
    assert 0 < item["score"] <= round(0.7 * 0.9, 6)

    for who in ("member", "agent"):
        hidden = await call(client, world, who, "GET", "/api/v1/context-pack/", params={"ref": ref})
        assert hidden.status_code == 200, (who, hidden.text)
        section = next(s for s in hidden.json()["sections"] if s["name"] == "passages")
        assert section["items"] == [] and section["omitted"] == 0
        _hidden(hidden, number, world)


async def test_a_verified_transcript_ranks_its_passage_higher(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    ref, number = await _discussed(client, world, db_session)
    before = await call(client, world, "participant", "GET", "/api/v1/context-pack/", params={"ref": ref})
    low = next(s for s in before.json()["sections"] if s["name"] == "passages")["items"][0]["score"]
    # Only a person signed in may mark a transcript verified.
    headers = await session_headers(client, world, "author")
    verified = await client.post(f"{world.base}{number}/verify/", headers=headers)
    assert verified.status_code == 200, verified.text
    after = await call(client, world, "participant", "GET", "/api/v1/context-pack/", params={"ref": ref})
    item = next(s for s in after.json()["sections"] if s["name"] == "passages")["items"][0]
    assert item["citation"]["verified"] is True and item["status"] == "verified"
    assert item["score"] == pytest.approx(low / 0.9, rel=1e-3)


async def _map_speaker(client: AsyncClient, w: World, number: int, label: str, who: str) -> None:
    speakers = await call(client, w, "author", "GET", f"{w.base}{number}/speakers/")
    assert speakers.status_code == 200, speakers.text
    speaker = next(s for s in speakers.json()["items"] if s["label"] == label)
    url = f"{w.base}{number}/speakers/{speaker['id']}/"
    resp = await call(client, w, "author", "PATCH", url, json={"user_id": w.user(who).id})
    assert resp.status_code == 200, resp.text


async def _speakers_on(db: AsyncSession, project: Project) -> None:
    project.settings = {**(project.settings or {}), "graph_people_edges": ["meeting_speaker"]}
    await db.commit()


async def test_who_knows_counts_the_speaker_only_for_a_reader_who_may_open_the_meeting(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    ref, number = await _discussed(client, world, db_session)
    await _map_speaker(client, world, number, SPEAKER, "participant")
    path = f"/api/v1/projects/{world.project.key}/who-knows/"
    params = {"ref": ref, "include_assignee": "false"}

    # Switched off (the default): nobody is named from the meeting.
    off = await call(client, world, "participant", "GET", path, params=params)
    assert off.status_code == 422, off.text

    await _speakers_on(db_session, world.project)
    seen = await call(client, world, "participant", "GET", path, params=params)
    assert seen.status_code == 200, seen.text
    people = seen.json()["people"]
    assert [p["login"] for p in people] == [world.user("participant").login]
    assert people[0]["evidence"] == [{"ref": f"meeting:{world.project.key}/{number}", "kinds": ["spoke_in"]}]

    for who in ("member", "agent"):
        hidden = await call(client, world, who, "GET", path, params=params)
        assert hidden.status_code == 200, (who, hidden.text)
        assert hidden.json()["people"] == []
        _hidden(hidden, number, world)


async def test_spoke_in_edges_name_speakers_of_a_meeting_root(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    _ref, number = await _discussed(client, world, db_session)
    await _map_speaker(client, world, number, SPEAKER, "participant")
    meeting_ref = f"meeting:{world.project.key}/{number}"
    quiet = await _links(client, world, "participant", meeting_ref)
    assert not any(e["kind"] == "spoke_in" for e in quiet.json()["edges"])
    await _speakers_on(db_session, world.project)
    resp = await _links(client, world, "participant", meeting_ref, kinds="spoke_in")
    edges = [e for e in resp.json()["edges"] if e["kind"] == "spoke_in"]
    assert [(e["target"], e["label"]) for e in edges] == [(f"user:{world.user('participant').login}", "2")]


async def test_an_edge_of_a_meeting_in_another_project_reaches_only_its_members(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """``scoped`` reads project B only: an open meeting of the world's project that discussed an issue of B is
    not theirs to see."""
    from tests.factories.issue import IssueFactory

    issue = IssueFactory.build(
        project_id=world.other.id,
        project_key=world.other.key,
        sequence_number=1,
        tracker_id=world.tracker_id,
        status_id=world.status_id,
        priority_id=world.priority_id,
        author_id=world.user("manager").id,
        subject="Cross project",
    )
    db_session.add(issue)
    await db_session.flush()
    issue.root_id = issue.id
    world.other.issue_sequence = 1
    await db_session.commit()
    ref = f"{world.other.key}-1"
    number = await meeting(client, world, restricted=False)
    made = await call(client, world, "admin", "POST", f"{world.base}{number}/links/", json={"target": ref})
    assert made.status_code == 201, made.text

    resp = await _links(client, world, "scoped", ref)
    assert resp.status_code == 200, resp.text
    assert not any(e["kind"] == "discussed_in" for e in resp.json()["edges"]), resp.text
    _hidden(resp, number, world)


async def test_mcp_lines_quote_the_meeting_in_a_block_only_for_a_participant(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    from specivo.mcp.tools.links import _get_links, _link_lines
    from specivo.testing.untrusted import split_marked

    ref, number = await _discussed(client, world, db_session)
    meeting_ref = f"meeting:{world.project.key}/{number}"
    issue = world.issues["Export plan"]

    participant = world.user("participant")
    shown = split_marked("\n".join(await _link_lines(db_session, participant, ("issue", issue.id))))
    meetings = [line for line in shown.outside if line.startswith("Conversations: ")]
    assert len(meetings) == 1 and meeting_ref in meetings[0] and SECRET in meetings[0]
    quotes = [b for b in shown.blocks if b.label == "conversation quotes"]
    assert len(quotes) == 1 and PHRASE in "\n".join(quotes[0].lines)
    assert all(PHRASE not in line for line in shown.outside)

    compact = split_marked(await _get_links(db_session, participant, ref, format="compact"))
    assert any("discussed_in:discussed" in line and "(p2, p4)" in line for line in compact.outside), compact
    assert all(PHRASE not in line for line in compact.outside)
    assert any(PHRASE in "\n".join(b.lines) for b in compact.blocks)
    as_json = await _get_links(db_session, participant, ref)
    assert f"{meeting_ref}#p2" in as_json and PHRASE not in as_json

    for who in ("member", "agent"):
        reader = world.user(who)
        # The agent reads as an MCP call would: bound by the person it works for.
        with acting_principal.as_account(reader):
            lines = "\n".join(await _link_lines(db_session, reader, ("issue", issue.id)))
            outs = [await _get_links(db_session, reader, ref, format=fmt) for fmt in ("json", "compact")]
        for text in (SECRET, PHRASE, meeting_ref, "Conversations:"):
            assert text not in lines, (who, text, lines)
        for out in outs:
            for text in (SECRET, PHRASE, meeting_ref):
                assert text not in out, (who, text)


async def test_decision_version_and_user_roots_hide_a_meeting_the_reader_may_not_open(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """The second hop out of a hidden meeting: its decision, its version and its speaker's own root and degree."""
    version = await call(
        client, world, "manager", "POST", f"/api/v1/projects/{world.project.key}/versions/", json={"name": "3.0"}
    )
    assert version.status_code == 201, version.text
    number = await meeting(client, world, restricted=True, fixed_version_id=version.json()["id"])
    meeting_ref = f"meeting:{world.project.key}/{number}"
    decided = await mark_decision(client, world, "author", number, 2)
    assert decided.status_code == 201, decided.text
    await _map_speaker(client, world, number, SPEAKER, "participant")
    await _speakers_on(db_session, world.project)
    roots = (
        f"decision:{world.project.key}/{decided.json()['number']}",
        f"version:{world.project.key}/3.0",
        f"user:{world.user('participant').login}",
    )
    seen = await _links(client, world, "participant", roots[2], kinds="spoke_in")
    assert any(e["target"] == meeting_ref or e["source"] == meeting_ref for e in seen.json()["edges"]), seen.text

    for who in ("member", "agent"):
        for root in roots:
            resp = await _links(client, world, who, root, depth=2)
            assert resp.status_code in (200, 404), (who, root, resp.text)
            _hidden(resp, number, world)
        # The speaker's degree, seen from a read that names them, counts no hidden meeting.
        person = await _links(client, world, who, roots[2], kinds="spoke_in")
        if person.status_code == 200:
            assert not person.json()["root"].get("degree"), (who, person.text)


async def test_a_hidden_meetings_links_take_no_place_under_the_path_cap(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cap's worth of excerpts of a restricted meeting linked to the start leaves "no path" as it was."""
    # Both ends discovered leave 3 nodes of 5: each read is capped at 4 rows, the excerpts linked below.
    monkeypatch.setattr("specivo.services.entity_link_query.ENTITY_LINKS_PATH_NODE_BUDGET", 5)
    start = await add_issue(db_session, world, "Cap start")
    goal = await add_issue(db_session, world, "Cap goal")
    ends = (("issue", start.id), ("issue", goal.id))

    async def answers() -> dict[str, dict[str, Any]]:
        out = {}
        for who in ("member", "agent"):
            reader = world.user(who)
            with acting_principal.as_account(reader):
                out[who] = (await find_path(db_session, reader, *ends)).as_dict()
        return out

    before = await answers()
    assert [a["reason"] for a in before.values()] == ["no_path_within_4_hops"] * 2
    number = await meeting(client, world, restricted=True)
    for passage in (1, 2, 3, 4):
        resp = await link(client, world, "author", number, passage, f"{world.project.key}-{start.sequence_number}")
        assert resp.status_code == 201, resp.text
    assert await answers() == before
    seen = (await find_path(db_session, world.user("participant"), *ends)).as_dict()
    assert seen["reason"] == "budget_exhausted", seen
