"""Passage links over REST: link variants, checks, issues from passages, the issue-key rule and transcript edits.

Driven as non-admin users with API keys (``meeting_world``). The visibility
of quotes across readers and agents is in ``test_meeting_quotes_visibility``.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Passage
from specivo.models.issue import Issue
from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.role import Role
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting, join
from tests.integration.passage_link_helpers import (
    RuleRuns,
    code,
    import_transcript,
    issue_quotes_path,
    link,
    links,
    passages,
    session_headers,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

CUES = (
    ("Alex Kim", "Good morning, everyone."),
    ("Nok Sriwan", "The rollout plan needs one more review before Friday."),
    ("Alex Kim", "Then we ship on Monday."),
    ("Nok Sriwan", "Agreed."),
)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    # The manager (``*``) creates issues; the author edits issues and pages and manages meetings, adds no issues.
    return await build_world(db_session, "PLA")


@pytest.fixture
def rules(monkeypatch: pytest.MonkeyPatch) -> RuleRuns:
    return RuleRuns(monkeypatch)


async def _meeting(client: AsyncClient, w: World, *cues: tuple[str, str], **fields: object) -> int:
    number = int((await create_meeting(client, w, **fields))["number"])
    resp = await import_transcript(client, w, number, *(cues or CUES))
    assert resp.status_code == 201, resp.text
    return number


async def _wiki_page(db: AsyncSession, w: World, title: str) -> str:
    from specivo.services.wiki_service import WikiService

    page, _content = await WikiService().create_page(db, w.project.id, title, "Notes", w.user("manager"))
    await db.commit()
    return f"wiki:{w.project.key}/{page.slug}"


async def _meeting_id(db: AsyncSession, w: World, number: int) -> int:
    """The id of the meeting's conversation: the rule runs per conversation."""
    return int(
        await db.scalar(
            select(Meeting.conversation_id).where(Meeting.project_id == w.project.id, Meeting.number == number)
        )
        or 0
    )


async def _count_links(db: AsyncSession) -> int:
    return int(await db.scalar(select(func.count()).select_from(PassageLink)) or 0)


def _key(w: World, name: str) -> str:
    return f"{w.project.key}-{w.issues[name].sequence_number}"


# ---------------------------------------------------------------------------
# Link variants and their quotes
# ---------------------------------------------------------------------------


async def test_a_passage_a_range_and_a_span_link_and_quote(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Rollout")
    page = await _wiki_page(db_session, world, "Rollout notes")
    number = await _meeting(client, world)
    speakers = (await call(client, world, "author", "GET", f"{world.base}{number}/speakers/")).json()["items"]
    nok = next(s for s in speakers if s["label"] == "Nok Sriwan")
    resp = await call(
        client, world, "author", "PATCH", f"{world.base}{number}/speakers/{nok['id']}/",
        json={"user_id": world.user("participant").id},
    )  # fmt: skip
    assert resp.status_code == 200, resp.text

    single = await link(client, world, "author", number, 2, _key(world, "Rollout"))
    assert single.status_code == 201, single.text
    ranged = await link(client, world, "author", number, 2, page, end_number=4)
    assert ranged.status_code == 201, ranged.text
    span = await link(
        client, world, "author", number, 3, _key(world, "Rollout"), span_start=16, span_end=22, link_type="action_for"
    )
    assert span.status_code == 201, span.text
    assert (span.json()["span_start"], span.json()["span_end"]) == (16, 22)
    assert single.json()["provenance"]["origin"] == "agent"  # through an API key
    assert single.json()["provenance"]["on_behalf_of"]["login"] == world.user("author").login

    listed = await links(client, world, "author", number)
    assert [(item["passage_number"], item["end_number"], item["target_type"]) for item in listed] == [
        (2, None, "issue"),
        (2, 4, "wiki_page"),
        (3, None, "issue"),
    ]
    # The member may not read the wiki: the link to the page is left out for them.
    assert [item["target_type"] for item in await links(client, world, "member", number)] == ["issue", "issue"]
    assert [item["passage_number"] for item in await links(client, world, "member", number, passage=3)] == [3]

    # Criterion 1: the quote of the issue for a reader who may open the meeting.
    resp = await call(client, world, "member", "GET", issue_quotes_path(_key(world, "Rollout")))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total_count"] == 2
    first, second = body["items"]
    assert first["text"] == "The rollout plan needs one more review before Friday."
    assert first["speaker"] == "PLA participant"
    assert first["meeting_title"] == "Weekly planning"
    assert first["meeting_starts_at"].startswith("2026-12-03")
    assert first["start_ms"] == 4000
    assert first["verified"] is False
    assert first["anchor"] == f"meeting:{world.project.key}/{number}#p2"
    assert first["provenance"]["origin"] == "agent"
    assert first["provenance"]["confirmation"] == "explicit"
    assert (second["text"], second["link_type"]) == ("Monday", "action_for")

    page_quotes = await call(
        client,
        world,
        "author",
        "GET",
        f"/api/v1/projects/{world.project.key}/wiki/{page.split('/')[-1]}/meeting-quotes/",
    )
    assert page_quotes.status_code == 200, page_quotes.text
    assert page_quotes.json()["items"][0]["text"] == (
        "The rollout plan needs one more review before Friday. Then we ship on Monday. Agreed."
    )

    # Verified once a person marks the transcript.
    resp = await client.post(f"{world.base}{number}/verify/", headers=await session_headers(client, world, "author"))
    assert resp.status_code == 200, resp.text
    again = (await call(client, world, "member", "GET", issue_quotes_path(_key(world, "Rollout")))).json()
    assert again["items"][0]["verified"] is True


async def test_a_quote_is_cut_to_600_characters(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    await add_issue(db_session, world, "Long")
    words = "สวัสดีครับ " * 120  # Thai: combining marks may not be cut off their base
    number = await _meeting(client, world, ("Alex Kim", words.strip()))
    assert (await link(client, world, "author", number, 1, _key(world, "Long"))).status_code == 201
    quote = (await call(client, world, "member", "GET", issue_quotes_path(_key(world, "Long")))).json()["items"][0]
    assert quote["truncated"] is True
    assert len(quote["text"]) <= 600
    assert words.strip().startswith(quote["text"])


async def test_links_are_unique_and_ranges_and_spans_are_checked(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Unique")
    target = _key(world, "Unique")
    number = await _meeting(client, world)
    assert (await link(client, world, "author", number, 1, target)).status_code == 201
    again = await link(client, world, "author", number, 1, target)
    assert again.status_code == 422 and code(again) == "link_exists"
    # Another type to the same target is another link.
    assert (await link(client, world, "author", number, 1, target, link_type="action_for")).status_code == 201

    for body in (
        {"end_number": 1},  # not after the passage: treated as the passage itself, so it exists already
    ):
        resp = await link(client, world, "author", number, 1, target, **body)
        assert resp.status_code == 422 and code(resp) == "link_exists"
    backwards = await link(client, world, "author", number, 3, target, end_number=2)
    assert backwards.status_code == 422 and code(backwards) == "bad_passage_range"
    # Numbers are per meeting: a number this meeting does not have is no end, whatever other meetings hold.
    assert 9 in await passages(client, world, await _meeting(client, world, *CUES, *CUES, ("Alex Kim", "Ninth.")))
    elsewhere = await link(client, world, "author", number, 2, target, end_number=9)
    assert elsewhere.status_code == 404 and code(elsewhere) == "not_found"
    outside = await link(client, world, "author", number, 2, target, span_start=10, span_end=500)
    assert outside.status_code == 422 and code(outside) == "bad_link_span"
    # One offset alone runs to the passage's other edge; offsets out of order are refused.
    half = await link(client, world, "author", number, 2, target, span_start=2)
    assert half.status_code == 201 and half.json()["span_end"] == len(CUES[1][1]), half.text
    for body in (
        {"span_start": 5, "span_end": 3},
        {"link_type": "created_from"},
    ):
        resp = await link(client, world, "author", number, 2, target, **body)
        assert resp.status_code == 422, (body, resp.text)
    missing = await link(client, world, "author", number, 99, target)
    assert missing.status_code == 404


async def test_targets_the_caller_may_not_see_are_404_and_may_not_change_403(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Visible")
    page = await _wiki_page(db_session, world, "Plan page")
    private = await add_issue(db_session, world, "Private", private_by="manager")
    number = await _meeting(client, world)
    for target in (f"{world.project.key}-{private.sequence_number}", f"{world.project.key}-999", "wiki:PLA/nowhere"):
        resp = await link(client, world, "author", number, 1, target)
        assert resp.status_code == 404, (target, resp.text)
    # ``meeting_only`` manages meetings but may neither edit issues nor manage the wiki.
    for target in (_key(world, "Visible"), page):
        resp = await link(client, world, "meeting_only", number, 1, target)
        assert resp.status_code == 403, (target, resp.text)
        resp = await link(client, world, "agent_for_meeting_only", number, 1, target)
        assert resp.status_code == 403 and code(resp) == "on_behalf_of_not_permitted", resp.text
    # A reader who may not manage meetings: 403 before the target is looked at.
    resp = await link(client, world, "participant", number, 1, _key(world, "Visible"))
    assert resp.status_code == 403
    assert await _count_links(db_session) == 0

    made = (await link(client, world, "author", number, 1, _key(world, "Visible"))).json()
    url = f"{world.base}{number}/passage-links/{made['id']}/"
    assert (await call(client, world, "meeting_only", "DELETE", url)).status_code == 403
    assert (await call(client, world, "author", "DELETE", url)).status_code == 204
    assert (await call(client, world, "author", "DELETE", url)).status_code == 404


# ---------------------------------------------------------------------------
# Issues from passages
# ---------------------------------------------------------------------------


async def test_creating_an_issue_from_a_passage_copies_the_quote_by_choice(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    open_meeting = await _meeting(client, world)
    restricted = await _meeting(
        client,
        world,
        visibility="participants",
        participants=[{"user_id": world.user(n).id} for n in ("manager", "participant")],
    )
    phrase = "The rollout plan needs one more review before Friday."
    body = {"subject": "Review the rollout plan", "tracker_id": world.tracker_id, "parts": [{"from": 2}]}

    refused = await call(client, world, "author", "POST", f"{world.base}{open_meeting}/excerpt-issue/", json=body)
    assert refused.status_code == 403  # the author may not add issues

    # A restricted meeting: the quote is not copied unless asked for.
    url = f"{world.base}{restricted}/excerpt-issue/"
    made = await call(client, world, "manager", "POST", url, json=body)
    assert made.status_code == 201, made.text
    assert made.json()["quote_copied"] is False
    assert made.json()["link"]["link_type"] == "created_from"
    issue = await db_session.get(Issue, made.json()["issue_id"])
    assert issue is not None and phrase not in (issue.description or "")

    copied = await call(client, world, "manager", "POST", url, json={**body, "copy_quote": True})
    assert copied.status_code == 201 and copied.json()["quote_copied"] is True
    issue = await db_session.get(Issue, copied.json()["issue_id"])
    assert issue is not None and phrase in (issue.description or "")
    assert f"meeting:{world.project.key}/{restricted}#p2" in (issue.description or "")

    # An open meeting copies by default; the issue may live in another project where the caller adds issues.
    other = await call(
        client, world, "manager", "POST", f"{world.base}{open_meeting}/excerpt-issue/",
        json={**body, "description": "From the planning call."},
    )  # fmt: skip
    assert other.status_code == 201 and other.json()["quote_copied"] is True
    issue = await db_session.get(Issue, other.json()["issue_id"])
    assert issue is not None and (issue.description or "").startswith("From the planning call.\n\n> ")
    quotes = (await call(client, world, "member", "GET", issue_quotes_path(other.json()["issue_ref"]))).json()
    assert [q["link_type"] for q in quotes["items"]] == ["created_from"]

    # A project the caller may not add issues to: 403; one they may not reach: 404.
    resp = await call(
        client, world, "author", "POST", f"{world.base}{open_meeting}/excerpt-issue/",
        json={**body, "project_key": world.other.key},
    )  # fmt: skip
    assert resp.status_code in (403, 404)


async def test_issue_text_escapes_markdown_from_the_passage(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world, ("Alex Kim", "See ![logo](http://example.test/x.png) and *this*."))
    body = {"subject": "Logo", "tracker_id": world.tracker_id, "parts": [{"from": 1}]}
    made = await call(client, world, "manager", "POST", f"{world.base}{number}/excerpt-issue/", json=body)
    assert made.status_code == 201, made.text
    issue = await db_session.get(Issue, made.json()["issue_id"])
    assert issue is not None
    assert "\\!\\[logo\\]\\(http://example.test/x.png\\) and \\*this\\*." in (issue.description or "")


# ---------------------------------------------------------------------------
# The issue-key rule
# ---------------------------------------------------------------------------


async def test_issue_keys_in_passages_link_by_rule(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    await add_issue(db_session, world, "Seventeen")
    key = _key(world, "Seventeen")
    number = await _meeting(
        client,
        world,
        ("Alex Kim", f"We should close {key} first."),
        ("Nok Sriwan", f"Agreed ({key})."),
        ("Alex Kim", f"Not X{key} and not {key.lower()}."),
        ("Nok Sriwan", f"And {world.project.key}-999 does not exist."),
    )
    meeting_id = await _meeting_id(db_session, world, number)
    assert await _count_links(db_session) == 0  # nothing before the task runs
    assert set(rules.queued) == {meeting_id}  # queued by the import's commit
    added = await rules.run(db_session)
    assert added == [(2, 0)]
    found = await links(client, world, "author", number)
    assert [(item["passage_number"], item["target_ref"]) for item in found] == [(1, key), (2, key)]
    assert all(item["provenance"]["origin"] == "rule" for item in found)
    assert all(item["provenance"]["detail"] == "issue_key" for item in found)
    assert all(item["provenance"]["confirmation"] == "unconfirmed" for item in found)
    assert all(item["provenance"]["acting"] == "autonomous" for item in found)

    # Idempotent.
    rules.queue_all(meeting_id)
    assert await rules.run(db_session) == [(0, 0)]

    # Rejected: stays rejected, gives no quote, and a re-run does not bring it back.
    rejected = await call(
        client, world, "author", "POST", f"{world.base}{number}/passage-links/{found[0]['id']}/reject/"
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["provenance"]["confirmation"] == "rejected"
    rules.queue_all(meeting_id)
    assert await rules.run(db_session) == [(0, 0)]
    assert await _count_links(db_session) == 2
    quotes = (await call(client, world, "author", "GET", issue_quotes_path(key))).json()
    assert [q["passage_number"] for q in quotes["items"]] == [2]

    # Confirmed: stays when the text changes; an unconfirmed one follows the text.
    confirmed = await call(
        client, world, "author", "POST", f"{world.base}{number}/passage-links/{found[1]['id']}/confirm/"
    )
    assert confirmed.status_code == 200 and confirmed.json()["provenance"]["confirmation"] == "agent_confirmed"
    two = (await passages(client, world, number))[2]
    two_id = await db_session.scalar(
        select(Passage.id).where(Passage.conversation_id == meeting_id, Passage.number == 2)
    )
    resp = await call(
        client, world, "author", "PATCH", f"{world.base}{number}/passages/2/",
        json={"lock_version": two["lock_version"], "text": "Agreed."},
    )  # fmt: skip
    assert resp.status_code == 200
    # Queued by the edit's commit: that passage only, with who edited it.
    assert [(run.conversation_id, run.passage_ids) for run in rules.runs] == [(meeting_id, (two_id,))]
    assert rules.runs[0].actor is not None and rules.runs[0].actor.user_id == world.user("author").id
    assert await rules.run(db_session) == [(0, 0)]
    assert [item["passage_number"] for item in await links(client, world, "author", number)] == [1, 2]

    # A deliberate link cannot be confirmed or rejected; it is removed instead.
    made = (await link(client, world, "author", number, 3, key)).json()
    for action in ("confirm", "reject"):
        resp = await call(client, world, "author", "POST", f"{world.base}{number}/passage-links/{made['id']}/{action}/")
        assert resp.status_code == 422 and code(resp) == "link_not_pending"


async def test_rule_links_follow_the_text_and_never_block_edits(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    await add_issue(db_session, world, "Moved")
    key = _key(world, "Moved")
    number = await _meeting(client, world, ("Alex Kim", f"Look at {key}."), ("Alex Kim", "Fine."))
    await rules.run(db_session)
    assert len(await links(client, world, "author", number)) == 1
    one = (await passages(client, world, number))[1]
    resp = await call(
        client, world, "author", "PATCH", f"{world.base}{number}/passages/1/",
        json={"lock_version": one["lock_version"], "text": "Look at nothing."},
    )  # fmt: skip
    assert resp.status_code == 200
    assert await rules.run(db_session) == [(0, 1)]
    assert await links(client, world, "author", number) == []

    # An unconfirmed rule link neither blocks deleting its passage nor replacing the transcript.
    resp = await import_transcript(client, world, number, ("Alex Kim", f"Back to {key}."), ("Alex Kim", "Fine."))
    assert resp.status_code == 201, resp.text
    await rules.run(db_session)
    first = min(await passages(client, world, number))
    assert len(await links(client, world, "author", number)) == 1
    assert (await call(client, world, "author", "DELETE", f"{world.base}{number}/passages/{first}/")).status_code == 204
    assert await links(client, world, "author", number) == []


# ---------------------------------------------------------------------------
# Links follow transcript edits
# ---------------------------------------------------------------------------


async def test_split_keeps_each_link_on_the_part_that_holds_it(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    for name in ("Whole", "Head", "Tail", "Across", "Range"):
        await add_issue(db_session, world, name)
    text = "First half of it. Second half of it."
    number = await _meeting(client, world, ("Alex Kim", "Opening."), ("Alex Kim", text))
    assert (await link(client, world, "author", number, 2, _key(world, "Whole"))).status_code == 201
    head = await link(client, world, "author", number, 2, _key(world, "Head"), span_start=0, span_end=10)
    tail = await link(client, world, "author", number, 2, _key(world, "Tail"), span_start=18, span_end=29)
    across = await link(client, world, "author", number, 2, _key(world, "Across"), span_start=6, span_end=24)
    ranged = await link(client, world, "author", number, 1, _key(world, "Range"), end_number=2)
    assert all(r.status_code == 201 for r in (head, tail, across, ranged))

    resp = await call(client, world, "author", "POST", f"{world.base}{number}/passages/2/split/", json={"at": 18})
    assert resp.status_code == 200, resp.text
    second = resp.json()["passages"][1]["number"]
    by_target = {item["target_ref"]: item for item in await links(client, world, "author", number)}
    assert (by_target[_key(world, "Whole")]["passage_number"], by_target[_key(world, "Whole")]["span_start"]) == (
        2,
        None,
    )
    assert (by_target[_key(world, "Head")]["passage_number"], by_target[_key(world, "Head")]["span_end"]) == (2, 10)
    moved = by_target[_key(world, "Tail")]
    assert (moved["passage_number"], moved["span_start"], moved["span_end"]) == (second, 0, 11)
    # Words in both parts: a range of both, from the span's start in the first to its end in the second.
    spread = by_target[_key(world, "Across")]
    assert (spread["passage_number"], spread["end_number"], spread["span_start"], spread["span_end"]) == (
        2,
        second,
        6,
        6,
    )
    assert by_target[_key(world, "Range")]["end_number"] == second

    quotes = (await call(client, world, "author", "GET", issue_quotes_path(_key(world, "Tail")))).json()["items"]
    assert quotes[0]["text"] == "Second half"


async def test_merge_moves_links_to_the_first_and_each_keeps_its_words(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    for name in ("Both", "Second", "Range"):
        await add_issue(db_session, world, name)
    number = await _meeting(client, world, ("Alex Kim", "One two."), ("Alex Kim", "Three four."), ("Alex Kim", "Five."))
    assert (
        await link(client, world, "author", number, 1, _key(world, "Both"), span_start=0, span_end=3)
    ).status_code == 201
    assert (
        await link(client, world, "author", number, 2, _key(world, "Both"), span_start=6, span_end=10)
    ).status_code == 201
    assert (
        await link(client, world, "author", number, 2, _key(world, "Second"), span_start=0, span_end=5)
    ).status_code == 201
    assert (await link(client, world, "author", number, 1, _key(world, "Range"), end_number=2)).status_code == 201

    resp = await call(client, world, "author", "POST", f"{world.base}{number}/passages/1/merge/")
    assert resp.status_code == 200, resp.text
    assert resp.json()["passages"][0]["text"] == "One two. Three four."
    found = await links(client, world, "author", number)
    by_target = {item["target_ref"]: item for item in found}
    assert len(found) == 4
    both = sorted(
        (f["passage_number"], f["span_start"], f["span_end"]) for f in found if f["target_ref"] == _key(world, "Both")
    )
    assert both == [(1, 0, 3), (1, 15, 19)]  # two excerpts of one target: each keeps quoting its own words
    second = by_target[_key(world, "Second")]
    assert (second["passage_number"], second["span_start"], second["span_end"]) == (1, 9, 14)
    assert (by_target[_key(world, "Range")]["passage_number"], by_target[_key(world, "Range")]["end_number"]) == (
        1,
        None,
    )
    quote = (await call(client, world, "author", "GET", issue_quotes_path(_key(world, "Second")))).json()["items"][0]
    assert quote["text"] == "Three"


async def test_a_linked_passage_cannot_be_deleted_nor_its_transcript_replaced(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Kept")
    number = await _meeting(client, world)
    assert (await link(client, world, "author", number, 2, _key(world, "Kept"), end_number=3)).status_code == 201
    for passage in (2, 3):  # the start and the end of the range
        resp = await call(client, world, "author", "DELETE", f"{world.base}{number}/passages/{passage}/")
        assert resp.status_code == 409 and code(resp) == "passage_has_links", passage
    assert (await call(client, world, "author", "DELETE", f"{world.base}{number}/passages/4/")).status_code == 204

    resp = await import_transcript(client, world, number, ("Alex Kim", "Replaced."))
    assert resp.status_code == 409 and code(resp) == "transcript_has_links"
    # Appending is fine; replacing with force removes the links with the passages.
    assert (await import_transcript(client, world, number, ("Alex Kim", "More."), mode="append")).status_code == 201
    forced = await import_transcript(client, world, number, ("Alex Kim", "Replaced."), force_links="true")
    assert forced.status_code == 201, forced.text
    assert await links(client, world, "author", number) == []
    assert await _count_links(db_session) == 0


async def test_redaction_moves_or_widens_spans_to_cover_the_placeholder(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    for name in ("Before", "Over", "After"):
        await add_issue(db_session, world, name)
    text = "Open line. The code is 4417 9902. Close line."
    number = await _meeting(client, world, ("Alex Kim", text))
    secret = text.index("4417")
    spans = {"Before": (0, 9), "Over": (secret - 8, secret + 4), "After": (text.index("Close"), len(text))}
    for name, (start, end) in spans.items():
        resp = await link(client, world, "author", number, 1, _key(world, name), span_start=start, span_end=end)
        assert resp.status_code == 201, resp.text
    one = (await passages(client, world, number))[1]
    resp = await client.post(
        f"{world.base}{number}/passages/1/redact/",
        json={"start": secret, "end": secret + 9, "lock_version": one["lock_version"]},
        headers=await session_headers(client, world, "author"),
    )
    assert resp.status_code == 200, resp.text
    redacted = resp.json()["passages"][0]["text"]
    assert redacted == "Open line. The code is [redacted]. Close line."
    quotes = {}
    for name in spans:
        items = (await call(client, world, "author", "GET", issue_quotes_path(_key(world, name)))).json()["items"]
        quotes[name] = items[0]["text"]
    assert quotes == {"Before": "Open line", "Over": "code is [redacted]", "After": "Close line."}
    assert "4417" not in str(quotes)


async def test_merge_drops_a_rejected_rule_link_that_repeats_a_live_one(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    await add_issue(db_session, world, "Folded")
    key = _key(world, "Folded")
    number = await _meeting(client, world, ("Alex Kim", f"About {key}."), ("Alex Kim", "Yes, that one."))
    await rules.run(db_session)
    rule = (await links(client, world, "author", number))[0]
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/passage-links/{rule['id']}/reject/")
    assert resp.status_code == 200
    manual = await link(client, world, "author", number, 2, key, span_start=0, span_end=3)
    assert manual.status_code == 201

    resp = await call(client, world, "author", "POST", f"{world.base}{number}/passages/1/merge/")
    assert resp.status_code == 200, resp.text
    found = await links(client, world, "author", number)
    assert len(found) == 1
    assert (found[0]["id"], found[0]["passage_number"]) == (manual.json()["id"], 1)
    # The kept link quotes its own words, now in the merged passage.
    shift = len(f"About {key}.") + 1
    assert (found[0]["span_start"], found[0]["span_end"], found[0]["provenance"]["origin"]) == (
        shift,
        shift + 3,
        "agent",
    )
    await rules.run(db_session)
    assert len(await links(client, world, "author", number)) == 1


async def test_merge_keeps_a_span_and_a_range_of_one_target_as_two_links(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Wide")
    number = await _meeting(client, world)
    assert (
        await link(client, world, "author", number, 1, _key(world, "Wide"), span_start=0, span_end=4)
    ).status_code == 201
    assert (await link(client, world, "author", number, 2, _key(world, "Wide"), end_number=4)).status_code == 201
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/passages/1/merge/", json={"force": True})
    assert resp.status_code == 200, resp.text
    found = await links(client, world, "author", number)
    first = len(CUES[0][1]) + 1
    shapes = sorted(((f["passage_number"], f["end_number"], f["span_start"]) for f in found), key=repr)
    assert shapes == sorted([(1, None, 0), (1, 4, first)], key=repr), shapes


async def test_split_handles_whitespace_spans_whole_links_and_rule_links(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    for name in ("Blank", "Whole", "Said"):
        await add_issue(db_session, world, name)
    said = _key(world, "Said")
    text = f"Alpha beta. Then {said} gamma."
    number = await _meeting(client, world, ("Alex Kim", text))
    await rules.run(db_session)
    rule = (await links(client, world, "author", number))[0]
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/passage-links/{rule['id']}/reject/")
    assert resp.status_code == 200
    # Cut at the space: it is trimmed from both parts, and a span of only that space has no words left.
    cut = text.index(" Then")
    blank = await link(client, world, "author", number, 1, _key(world, "Blank"), span_start=cut, span_end=cut + 1)
    assert blank.status_code == 201
    assert (await link(client, world, "author", number, 1, _key(world, "Whole"))).status_code == 201

    resp = await call(client, world, "author", "POST", f"{world.base}{number}/passages/1/split/", json={"at": cut})
    assert resp.status_code == 200, resp.text
    second = resp.json()["passages"][1]["number"]
    by_target = {item["target_ref"]: item for item in await links(client, world, "author", number)}
    # A span of only the trimmed whitespace stays on the first part as the whole passage.
    assert (by_target[_key(world, "Blank")]["passage_number"], by_target[_key(world, "Blank")]["span_start"]) == (
        1,
        None,
    )
    # It says when its span was given up; the link to the whole passage never had one.
    assert by_target[_key(world, "Blank")]["span_dropped_at"] is not None
    assert by_target[_key(world, "Whole")]["span_dropped_at"] is None
    # A link to the whole passage covers both parts.
    assert (by_target[_key(world, "Whole")]["passage_number"], by_target[_key(world, "Whole")]["end_number"]) == (
        1,
        second,
    )
    # The rejected rule link follows its key into the second part, and stays rejected.
    moved = by_target[said]
    assert (moved["passage_number"], moved["provenance"]["confirmation"]) == (second, "rejected")
    await rules.run(db_session)
    assert len(await links(client, world, "author", number)) == 3


async def test_a_whole_passage_redaction_points_spans_at_the_placeholder(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Hidden")
    number = await _meeting(client, world, ("Alex Kim", "Everything here is secret."))
    assert (
        await link(client, world, "author", number, 1, _key(world, "Hidden"), span_start=11, span_end=18)
    ).status_code == 201
    resp = await client.post(
        f"{world.base}{number}/passages/1/redact/", json={}, headers=await session_headers(client, world, "author")
    )
    assert resp.status_code == 200, resp.text
    found = (await links(client, world, "author", number))[0]
    # The span now covers all of the passage's text, the placeholder: stored as the whole passage.
    assert (found["span_start"], found["span_end"]) == (None, None)
    quote = (await call(client, world, "author", "GET", issue_quotes_path(_key(world, "Hidden")))).json()["items"][0]
    assert quote["text"] == "[redacted]"


async def test_a_public_project_gets_no_quote_by_default(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    world.project.is_public = True
    await db_session.commit()
    number = await _meeting(client, world)
    body = {"subject": "Public", "tracker_id": world.tracker_id, "parts": [{"from": 2}]}
    made = await call(client, world, "manager", "POST", f"{world.base}{number}/excerpt-issue/", json=body)
    assert made.status_code == 201, made.text
    assert made.json()["quote_copied"] is False


async def test_the_rule_task_and_its_queueing_never_fail_on_a_gone_meeting_or_broker(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services import passage_link_hooks
    from specivo.services.passage_link_actor import RuleActor
    from specivo.services.passage_link_rules import link_conversation as link_meeting
    from specivo.tasks import meetings

    assert await link_meeting(db_session, 2_000_000_000) is None

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise ConnectionError("broker down")

    monkeypatch.setattr(meetings.link_passages, "apply_async", refuse)
    run = passage_link_hooks.RuleRun
    actor = RuleActor(7, None, None)
    assert passage_link_hooks.queue_rule_runs([run(1, None), run(1, (3,)), run(2, (5,)), run(2, (6,), actor)]) == 0
    merged = passage_link_hooks._merged([run(1, (3,)), run(1, None), run(2, (5,)), run(2, (6,)), run(2, (8,), actor)])
    assert merged == [run(1, None), run(2, (5, 6)), run(2, (8,), actor)]  # one run per conversation and actor


async def test_an_issue_in_another_project_gets_the_quote_only_on_request_and_without_the_anchor(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    manager_role = (await db_session.execute(select(Role).where(Role.name == "PLA Manager"))).scalar_one()
    await join(db_session, world.user("manager"), world.other, manager_role)
    await db_session.commit()
    clear_role_cache(db_session)
    number = await _meeting(client, world)
    phrase = "The rollout plan needs one more review before Friday."
    url = f"{world.base}{number}/excerpt-issue/"
    body = {
        "subject": "Elsewhere",
        "tracker_id": world.tracker_id,
        "project_key": world.other.key,
        "parts": [{"from": 2}],
    }
    made = await call(client, world, "manager", "POST", url, json=body)
    assert made.status_code == 201, made.text
    assert made.json()["quote_copied"] is False and made.json()["issue_ref"].startswith(f"{world.other.key}-")
    issue = await db_session.get(Issue, made.json()["issue_id"])
    assert issue is not None and phrase not in (issue.description or "")

    asked = await call(client, world, "manager", "POST", url, json={**body, "copy_quote": True})
    assert asked.status_code == 201 and asked.json()["quote_copied"] is True
    issue = await db_session.get(Issue, asked.json()["issue_id"])
    assert issue is not None and phrase in (issue.description or "")
    assert "meeting:" not in (issue.description or "") and world.project.key not in (issue.description or "")


async def test_the_rule_links_only_issues_of_the_meetings_project(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    foreign = IssueFactory.build(
        project_id=world.other.id,
        project_key=world.other.key,
        sequence_number=1,
        tracker_id=world.tracker_id,
        status_id=world.status_id,
        priority_id=world.priority_id,
        author_id=world.user("manager").id,
        subject="Foreign",
    )
    db_session.add(foreign)
    await db_session.flush()
    foreign.root_id = foreign.id
    await add_issue(db_session, world, "Home")
    number = await _meeting(
        client, world, ("Alex Kim", f"{world.other.key}-1 is approved, and {_key(world, 'Home')} too.")
    )
    assert await rules.run(db_session) == [(1, 0)]
    assert [item["target_ref"] for item in await links(client, world, "author", number)] == [_key(world, "Home")]


async def test_a_link_of_another_meeting_is_not_found(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Elsewhere")
    first = await _meeting(client, world)
    second = await _meeting(client, world)
    made = (await link(client, world, "author", first, 1, _key(world, "Elsewhere"))).json()
    for method, suffix in (("DELETE", ""), ("POST", "confirm/"), ("POST", "reject/")):
        resp = await call(client, world, "author", method, f"{world.base}{second}/passage-links/{made['id']}/{suffix}")
        assert resp.status_code == 404, (method, suffix)
    assert len(await links(client, world, "author", first)) == 1


async def test_paging_and_the_total_count_only_targets_the_reader_may_see(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    # The member reads issues and meetings, not the wiki: both pages are hidden from them.
    pages = [await _wiki_page(db_session, world, f"Hidden page {n}") for n in (1, 2)]
    for name in ("Seen one", "Seen two"):
        await add_issue(db_session, world, name)
    number = await _meeting(client, world)
    # Hidden targets first in reading order, so a page cut before filtering would come back short.
    for passage, target in ((1, pages[0]), (2, pages[1]), (3, _key(world, "Seen one")), (4, _key(world, "Seen two"))):
        assert (await link(client, world, "author", number, passage, target)).status_code == 201

    url = f"{world.base}{number}/passage-links/"
    first = (await call(client, world, "member", "GET", url, params={"limit": 2})).json()
    assert first["total_count"] == 2
    assert [item["target_ref"] for item in first["items"]] == [_key(world, "Seen one"), _key(world, "Seen two")]
    second = (await call(client, world, "member", "GET", url, params={"limit": 2, "offset": 2})).json()
    assert (second["items"], second["total_count"]) == ([], 2)
    assert "Hidden page" not in str(first) + str(second)
    # The author, who reads the wiki, gets all four.
    every = (await call(client, world, "author", "GET", url, params={"limit": 2})).json()
    assert every["total_count"] == 4 and len(every["items"]) == 2


async def test_an_excerpt_the_rule_made_is_neither_changed_nor_cited(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    await add_issue(db_session, world, "Keyed")
    await add_issue(db_session, world, "Other")
    key = _key(world, "Keyed")
    number = await _meeting(client, world, ("Alex Kim", f"About {key}."), ("Alex Kim", "Yes, that one."))
    await rules.run(db_session)
    [rule] = await links(client, world, "author", number)
    excerpts = f"{world.base}{number}/excerpts/"
    # The rule moves and drops its excerpts with the key's words: a person's change or citation would be lost.
    changed = await call(client, world, "author", "PATCH", f"{excerpts}{rule['excerpt_id']}/", json={"title": "Mine"})
    assert changed.status_code == 409 and code(changed) == "excerpt_made_by_rule"
    cited = await link(client, world, "author", number, None, _key(world, "Other"), excerpt_id=rule["excerpt_id"])
    assert cited.status_code == 409 and code(cited) == "excerpt_made_by_rule"
    # The same passage given as parts is the person's own excerpt.
    assert (await link(client, world, "author", number, 1, _key(world, "Other"))).status_code == 201
