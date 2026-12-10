"""Range links with offsets: where the words begin in the first passage and stop in the last.

A range quotes from its start offset in its first passage to its end offset
in its last (each optional: the whole passage at that end). Creating one
over REST checks the offsets against the texts; split, merge, edit and
redact keep them, so a range never quotes more (or other) words than it
did. Driven over REST as non-admin users with API keys (``meeting_world``),
as the other passage link tests; the pure merge rule is in
``tests/unit/test_passage_link_extents.py``.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.excerpt import ExcerptPart
from specivo.conversations.models.passage import REDACTED_PLACEHOLDER
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting
from tests.integration.passage_link_helpers import (
    code,
    import_transcript,
    issue_quotes_path,
    link,
    links,
    passages,
    session_headers,
    stored_part,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

OPENING = "Good morning."
FIRST = "We ship the rollout on Friday."
SECOND = "Then we review the dashboards."
CLOSING = "Agreed, see you then."
MERGED = f"{FIRST} {SECOND}"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "PRO")


async def _meeting(client: AsyncClient, w: World, *texts: str) -> int:
    number = int((await create_meeting(client, w))["number"])
    resp = await import_transcript(client, w, number, *(("Alex Kim", text) for text in texts))
    assert resp.status_code == 201, resp.text
    return number


def _key(w: World, name: str) -> str:
    return f"{w.project.key}-{w.issues[name].sequence_number}"


async def _link(client: AsyncClient, w: World, number: int, passage: int, name: str, **body: object) -> int:
    resp = await link(client, w, "author", number, passage, _key(w, name), **body)
    assert resp.status_code == 201, resp.text
    return int(resp.json()["id"])


async def _stored(db: AsyncSession, link_id: int) -> ExcerptPart:
    return await stored_part(db, link_id)


def _shape(link_row: ExcerptPart) -> tuple[int, int | None, int | None, int | None]:
    return (link_row.passage_number, link_row.end_passage_number, link_row.span_start, link_row.span_end)


async def _quote(client: AsyncClient, w: World, name: str) -> str:
    resp = await call(client, w, "author", "GET", issue_quotes_path(_key(w, name)))
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert len(items) == 1, items
    return str(items[0]["text"])


async def _review(client: AsyncClient, w: World, number: int, passage: int, action: str, **body: object) -> Response:
    resp = await call(client, w, "author", "POST", f"{w.base}{number}/passages/{passage}/{action}/", json=body)
    assert resp.status_code == 200, resp.text
    return resp


async def _edit(client: AsyncClient, w: World, number: int, passage: int, text: str) -> None:
    one = (await passages(client, w, number))[passage]
    body = {"lock_version": one["lock_version"], "text": text}
    resp = await call(client, w, "author", "PATCH", f"{w.base}{number}/passages/{passage}/", json=body)
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------


async def test_a_range_with_offsets_quotes_from_its_start_to_its_end(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    for name in ("Both", "Start", "End", "Edges"):
        await add_issue(db_session, world, name)
    number = await _meeting(client, world, FIRST, SECOND, CLOSING)
    rollout, review = FIRST.index("rollout"), SECOND.index("review") + len("review")
    both = await _link(client, world, number, 1, "Both", end_number=3, span_start=rollout, span_end=6)
    start = await _link(client, world, number, 1, "Start", end_number=2, span_start=rollout)
    end = await _link(client, world, number, 1, "End", end_number=2, span_end=review)
    # Offsets at a passage's own start and end are the whole passage at that end: none stored.
    edges = await _link(client, world, number, 1, "Edges", end_number=2, span_start=0, span_end=len(SECOND))

    assert _shape(await _stored(db_session, both)) == (1, 3, rollout, 6)
    assert _shape(await _stored(db_session, start)) == (1, 2, rollout, None)
    assert _shape(await _stored(db_session, end)) == (1, 2, None, review)
    assert _shape(await _stored(db_session, edges)) == (1, 2, None, None)
    assert await _quote(client, world, "Both") == f"{FIRST[rollout:]} {SECOND} Agreed"
    assert await _quote(client, world, "Start") == f"{FIRST[rollout:]} {SECOND}"
    assert await _quote(client, world, "End") == f"{FIRST} {SECOND[:review]}"
    assert await _quote(client, world, "Edges") == f"{FIRST} {SECOND}"
    listed = await links(client, world, "author", number)
    assert {(item["passage_number"], item["end_number"], item["span_start"], item["span_end"]) for item in listed} == {
        (1, 3, rollout, 6),
        (1, 2, rollout, None),
        (1, 2, None, review),
        (1, 2, None, None),
    }


async def test_range_offsets_outside_their_passages_are_refused(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Refused")
    target = _key(world, "Refused")
    number = await _meeting(client, world, FIRST, SECOND)
    for body, field in (
        ({"span_start": len(FIRST)}, "start_offset"),  # at the end of the first passage: no words of it
        ({"span_start": 500}, "start_offset"),
        ({"span_end": len(SECOND) + 1}, "end_offset"),
    ):
        resp = await link(client, world, "author", number, 1, target, end_number=2, **body)
        assert resp.status_code == 422 and code(resp) == "bad_link_span", (body, resp.text)
        assert resp.json()["errors"][0]["field"] == field, resp.json()
    for body in ({"span_start": -1}, {"span_end": 0}):
        resp = await link(client, world, "author", number, 1, target, end_number=2, **body)
        assert resp.status_code == 422, (body, resp.text)
    # An end number on the passage itself is no range: one offset alone runs to the passage's other edge.
    resp = await link(client, world, "author", number, 1, target, end_number=1, span_start=3)
    assert resp.status_code == 201, resp.text
    assert (resp.json()["end_number"], resp.json()["span_start"], resp.json()["span_end"]) == (None, 3, len(FIRST))
    # Without a range the end still comes after the start; with one each offset is in its own passage.
    resp = await link(client, world, "author", number, 1, target, span_start=9, span_end=4)
    assert resp.status_code == 422, resp.text
    resp = await link(client, world, "author", number, 1, target, end_number=2, span_start=9, span_end=4)
    assert resp.status_code == 201, resp.text


# ---------------------------------------------------------------------------
# Merge
# ---------------------------------------------------------------------------


async def test_merge_keeps_ranges_to_the_words_they_quoted(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    names = ("StartsOnSecond", "EndsOnFirst", "SpannedStart", "SpannedEnd", "Across", "Whole")
    for name in names:
        await add_issue(db_session, world, name)
    number = await _meeting(client, world, OPENING, FIRST, SECOND, CLOSING)
    review, ship = SECOND.index("review"), FIRST.index("ship") + len("ship")
    rollout, then = FIRST.index("rollout"), len("Then")
    ids = {
        # The two cases of the report: B..C and X..A, merging A and B.
        "StartsOnSecond": await _link(client, world, number, 3, "StartsOnSecond", end_number=4),
        "EndsOnFirst": await _link(client, world, number, 1, "EndsOnFirst", end_number=2),
        "SpannedStart": await _link(client, world, number, 3, "SpannedStart", end_number=4, span_start=review),
        "SpannedEnd": await _link(client, world, number, 1, "SpannedEnd", end_number=2, span_end=ship),
        # A..B with offsets: the span of its words in the merged passage.
        "Across": await _link(client, world, number, 2, "Across", end_number=3, span_start=rollout, span_end=then),
        "Whole": await _link(client, world, number, 1, "Whole", end_number=3),
    }

    resp = await _review(client, world, number, 2, "merge", force=True)
    assert resp.json()["passages"][0]["text"] == MERGED

    shift = len(FIRST) + 1
    expected = {
        "StartsOnSecond": ((2, 4, shift, None), f"{SECOND} {CLOSING}"),
        "EndsOnFirst": ((1, 2, None, len(FIRST)), f"{OPENING} {FIRST}"),
        "SpannedStart": ((2, 4, shift + review, None), f"{SECOND[review:]} {CLOSING}"),
        "SpannedEnd": ((1, 2, None, ship), f"{OPENING} {FIRST[:ship]}"),
        "Across": ((2, None, rollout, shift + then), MERGED[rollout : shift + then]),
        "Whole": ((1, 2, None, None), f"{OPENING} {MERGED}"),
    }
    for name, (shape, quote) in expected.items():
        stored = await _stored(db_session, ids[name])
        assert _shape(stored) == shape, name
        assert stored.span_dropped_at is None, name
        assert await _quote(client, world, name) == quote, name


async def test_merge_keeps_a_range_and_a_span_of_one_target_as_two_quotes(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Folded")
    number = await _meeting(client, world, FIRST, SECOND, CLOSING)
    ship = (FIRST.index("ship"), FIRST.index("ship") + len("ship"))
    review = SECOND.index("review")
    # Two excerpts linked to one target: a merge moves each, and each keeps quoting its own words.
    kept = await _link(client, world, number, 1, "Folded", span_start=ship[0], span_end=ship[1])
    moved = await _link(client, world, number, 2, "Folded", end_number=3, span_start=review, span_end=6)

    await _review(client, world, number, 1, "merge", force=True)

    assert _shape(await _stored(db_session, kept)) == (1, None, ship[0], ship[1])
    assert _shape(await _stored(db_session, moved)) == (1, 3, len(FIRST) + 1 + review, 6)
    quotes = (await call(client, world, "author", "GET", issue_quotes_path(_key(world, "Folded")))).json()["items"]
    assert sorted(q["text"] for q in quotes) == sorted(["ship", f"{MERGED[len(FIRST) + 1 + review :]} Agreed"])


# ---------------------------------------------------------------------------
# Split
# ---------------------------------------------------------------------------


async def test_split_inside_the_first_and_the_last_passage_keeps_each_offset_with_its_words(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    names = ("StartInFirstPart", "StartInSecondPart", "EndInFirstPart", "EndInSecondPart", "WholeEnd", "Spread")
    for name in names:
        await add_issue(db_session, world, name)
    head = "First half of it. Second half of it."
    tail = "Alpha beta. Gamma delta."
    number = await _meeting(client, world, head, tail)
    later, gamma = head.index("half of it.", 18), tail.index("Gamma")
    ids = {
        "StartInFirstPart": await _link(client, world, number, 1, "StartInFirstPart", end_number=2, span_start=6),
        "StartInSecondPart": await _link(client, world, number, 1, "StartInSecondPart", end_number=2, span_start=later),
        "EndInFirstPart": await _link(client, world, number, 1, "EndInFirstPart", end_number=2, span_end=5),
        "EndInSecondPart": await _link(
            client, world, number, 1, "EndInSecondPart", end_number=2, span_end=gamma + len("Gamma")
        ),
        "WholeEnd": await _link(client, world, number, 1, "WholeEnd", end_number=2),
    }
    # A span over the cut of the first split becomes a range of both parts, keeping its offsets.
    ids["Spread"] = await _link(client, world, number, 1, "Spread", span_start=6, span_end=24)

    first_split = await _review(client, world, number, 1, "split", at=18)
    head_two = int(first_split.json()["passages"][1]["number"])
    second_split = await _review(client, world, number, 2, "split", at=gamma)
    tail_two = int(second_split.json()["passages"][1]["number"])

    expected = {
        "StartInFirstPart": ((1, tail_two, 6, None), "half of it. Second half of it. Alpha beta. Gamma delta."),
        "StartInSecondPart": ((head_two, tail_two, 7, None), "half of it. Alpha beta. Gamma delta."),
        "EndInFirstPart": ((1, 2, None, 5), "First half of it. Second half of it. Alpha"),
        "EndInSecondPart": ((1, tail_two, None, 5), "First half of it. Second half of it. Alpha beta. Gamma"),
        "WholeEnd": ((1, tail_two, None, None), f"{head} {tail}"),
        "Spread": ((1, head_two, 6, 6), "half of it. Second"),
    }
    for name, (shape, quote) in expected.items():
        stored = await _stored(db_session, ids[name])
        assert _shape(stored) == shape, name
        assert stored.span_dropped_at is None, name
        assert await _quote(client, world, name) == quote, name


# ---------------------------------------------------------------------------
# Edit and redact
# ---------------------------------------------------------------------------


async def test_an_edit_moves_range_offsets_with_their_words_or_drops_them(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    for name in ("Moved", "Dropped"):
        await add_issue(db_session, world, name)
    number = await _meeting(client, world, FIRST, SECOND)
    rollout, review = FIRST.index("rollout"), SECOND.index("review") + len("review")
    moved = await _link(client, world, number, 1, "Moved", end_number=2, span_start=rollout)
    dropped = await _link(client, world, number, 1, "Dropped", end_number=2, span_end=review)

    # Words before the start offset: it moves with its words.
    edited_first = f"Today {FIRST[0].lower()}{FIRST[1:]}"
    await _edit(client, world, number, 1, edited_first)
    # The words at the end offset are gone: the range ends with the whole last passage, and says when.
    edited_second = "Then we check the dashboards."
    await _edit(client, world, number, 2, edited_second)

    stored = await _stored(db_session, moved)
    assert _shape(stored) == (1, 2, rollout + len("Today "), None)
    assert stored.span_dropped_at is None
    assert await _quote(client, world, "Moved") == f"{edited_first[rollout + 6 :]} {edited_second}"
    stored = await _stored(db_session, dropped)
    assert _shape(stored) == (1, 2, None, None)
    assert stored.span_dropped_at is not None
    assert await _quote(client, world, "Dropped") == f"{edited_first} {edited_second}"


async def test_redaction_moves_range_offsets_to_cover_the_placeholder(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    for name in ("EndsInside", "StartsInside", "StartsAfter"):
        await add_issue(db_session, world, name)
    secret_text = "Open line. The code is 4417 9902. Close line."
    number = await _meeting(client, world, OPENING, secret_text, CLOSING)
    secret, close = secret_text.index("4417"), secret_text.index("Close")
    ids = {
        "EndsInside": await _link(client, world, number, 1, "EndsInside", end_number=2, span_end=secret + 6),
        "StartsInside": await _link(client, world, number, 2, "StartsInside", end_number=3, span_start=secret + 2),
        "StartsAfter": await _link(client, world, number, 2, "StartsAfter", end_number=3, span_start=close),
    }
    two = (await passages(client, world, number))[2]
    resp = await client.post(
        f"{world.base}{number}/passages/2/redact/",
        json={"start": secret, "end": secret + 9, "lock_version": two["lock_version"]},
        headers=await session_headers(client, world, "author"),
    )
    assert resp.status_code == 200, resp.text
    redacted = f"Open line. The code is {REDACTED_PLACEHOLDER}. Close line."
    assert resp.json()["passages"][0]["text"] == redacted

    placeholder_end = secret + len(REDACTED_PLACEHOLDER)
    expected = {
        "EndsInside": ((1, 2, None, placeholder_end), f"{OPENING} {redacted[:placeholder_end]}"),
        "StartsInside": ((2, 3, secret, None), f"{redacted[secret:]} {CLOSING}"),
        "StartsAfter": ((2, 3, close - 9 + len(REDACTED_PLACEHOLDER), None), f"Close line. {CLOSING}"),
    }
    for name, (shape, quote) in expected.items():
        assert _shape(await _stored(db_session, ids[name])) == shape, name
        assert await _quote(client, world, name) == quote, name
        assert "4417" not in await _quote(client, world, name)


async def test_redaction_from_the_passage_start_leaves_a_range_start_as_none(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    for name in ("Partly", "Whole"):
        await add_issue(db_session, world, name)
    number = await _meeting(client, world, "Open line. The code is 4417 9902.", CLOSING, "Second secret 7781 here.")
    partly = await _link(client, world, number, 1, "Partly", end_number=2, span_start=5)
    # A redaction from 0 that covers the start offset: the range takes in the placeholder, from the start.
    one = (await passages(client, world, number))[1]
    resp = await client.post(
        f"{world.base}{number}/passages/1/redact/",
        json={"start": 0, "end": 9, "lock_version": one["lock_version"]},
        headers=await session_headers(client, world, "author"),
    )
    assert resp.status_code == 200, resp.text
    stored = await _stored(db_session, partly)
    assert _shape(stored) == (1, 2, None, None)
    assert (await _quote(client, world, "Partly")).startswith(REDACTED_PLACEHOLDER)

    # A whole-passage redaction of a range's first passage.
    await _link(client, world, number, 2, "Whole", end_number=3, span_start=8)
    two = (await passages(client, world, number))[2]
    resp = await client.post(
        f"{world.base}{number}/passages/2/redact/",
        json={"lock_version": two["lock_version"]},
        headers=await session_headers(client, world, "author"),
    )
    assert resp.status_code == 200, resp.text
    assert await _quote(client, world, "Whole") == f"{REDACTED_PLACEHOLDER} Second secret 7781 here."


async def test_an_edit_away_from_a_range_offset_keeps_it(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Kept")
    number = await _meeting(client, world, FIRST, SECOND)
    rollout, review = FIRST.index("rollout"), SECOND.index("review") + len("review")
    kept = await _link(client, world, number, 1, "Kept", end_number=2, span_start=rollout, span_end=review)

    # Words after the start offset and before the end offset change; the words at the offsets stay.
    await _edit(client, world, number, 1, "We ship the rollout on Monday.")
    await _edit(client, world, number, 2, "Than we review the dashboards.")

    stored = await _stored(db_session, kept)
    assert _shape(stored) == (1, 2, rollout, review)
    assert stored.span_dropped_at is None
    assert await _quote(client, world, "Kept") == "rollout on Monday. Than we review"


async def test_split_keeps_a_range_end_in_the_whitespace_at_the_cut_on_the_first_part(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Cut")
    head = "First half of it. Second half of it."
    number = await _meeting(client, world, OPENING, head)
    link_id = await _link(client, world, number, 1, "Cut", end_number=2, span_end=18)  # after the space at the cut

    await _review(client, world, number, 2, "split", at=18)

    # The end stops after the first part's words: all of that part, stored as none.
    assert _shape(await _stored(db_session, link_id)) == (1, 2, None, None)
    assert await _quote(client, world, "Cut") == f"{OPENING} First half of it."


async def test_a_range_over_thai_text_quotes_by_code_points(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Thai")
    greeting, plan = "สวัสดีครับ ทุกคน", "แผนงาน พร้อมแล้ว"
    number = await _meeting(client, world, greeting, plan)
    start, stop = greeting.index("ทุกคน"), len("แผนงาน")
    await _link(client, world, number, 1, "Thai", end_number=2, span_start=start, span_end=stop)
    assert await _quote(client, world, "Thai") == "ทุกคน แผนงาน"


async def test_merge_keeps_two_ranges_of_one_target_each_to_its_own_end(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Far")
    number = await _meeting(client, world, FIRST, SECOND, OPENING, CLOSING)
    first = await _link(client, world, number, 1, "Far", end_number=3, span_start=3, span_end=4)
    second = await _link(client, world, number, 2, "Far", end_number=4, span_start=5, span_end=6)

    await _review(client, world, number, 1, "merge", force=True)

    assert _shape(await _stored(db_session, first)) == (1, 3, 3, 4)
    assert _shape(await _stored(db_session, second)) == (1, 4, len(FIRST) + 1 + 5, 6)
