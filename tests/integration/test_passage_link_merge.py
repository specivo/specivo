"""Passage links after a merge (``POST .../passages/{n}/merge/``): every link keeps quoting the words it quoted.

A link to a whole passage becomes the span of that passage's words in the
merged text (or stays span-less when those words are the whole merged text);
ranges that touch the merged passages stay valid and keep to their words
(more in ``test_passage_link_range_offsets``). Driven over REST as
non-admin users with API keys (``meeting_world``), as the other passage link
tests; the merges of spanned links are in ``test_passage_links_api``. A rule
link without the issue-key detail moves like a link made on purpose, on a
merge and on a split.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Passage
from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.services.wiki_service import WikiService
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting
from tests.integration.passage_link_helpers import (
    RuleRuns,
    import_transcript,
    issue_quotes_path,
    link,
    links,
    rule_link_without_detail,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

FIRST = "We ship the rollout on Friday."
SECOND = "Then we review the dashboards."
MERGED = f"{FIRST} {SECOND}"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "PLM")


@pytest.fixture
def rules(monkeypatch: pytest.MonkeyPatch) -> RuleRuns:
    return RuleRuns(monkeypatch)


async def _meeting(client: AsyncClient, w: World, *cues: tuple[str, str]) -> int:
    number = int((await create_meeting(client, w))["number"])
    resp = await import_transcript(client, w, number, *cues)
    assert resp.status_code == 201, resp.text
    return number


def _key(w: World, name: str) -> str:
    return f"{w.project.key}-{w.issues[name].sequence_number}"


async def _link(client: AsyncClient, w: World, number: int, passage: int, target: str, **body: object) -> int:
    resp = await link(client, w, "author", number, passage, target, **body)
    assert resp.status_code == 201, resp.text
    return int(resp.json()["id"])


async def _merge(client: AsyncClient, w: World, number: int, passage: int = 1) -> Response:
    # Different speakers: forced, as in the report.
    resp = await call(client, w, "author", "POST", f"{w.base}{number}/passages/{passage}/merge/", json={"force": True})
    assert resp.status_code == 200, resp.text
    return resp


async def _stored(db: AsyncSession, link_id: int) -> PassageLink:
    found = await db.scalar(
        select(PassageLink).where(PassageLink.id == link_id).execution_options(populate_existing=True)
    )
    assert found is not None
    return found


async def _quote(client: AsyncClient, w: World, path: str) -> str:
    resp = await call(client, w, "author", "GET", path)
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert len(items) == 1, items
    return str(items[0]["text"])


async def test_whole_passage_links_become_the_span_of_their_own_words(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    for name in ("First", "Second"):
        await add_issue(db_session, world, name)
    page, _content = await WikiService().create_page(
        db_session, world.project.id, "Review notes", "Notes", world.user("manager")
    )
    await db_session.commit()
    number = await _meeting(client, world, ("Alex Kim", FIRST), ("Nok Sriwan", SECOND), ("Alex Kim", "Agreed."))
    first = await _link(client, world, number, 1, _key(world, "First"))
    second = await _link(client, world, number, 2, _key(world, "Second"))
    wiki = await _link(client, world, number, 2, f"wiki:{world.project.key}/{page.slug}")

    resp = await _merge(client, world, number)
    assert resp.json()["passages"][0]["text"] == MERGED

    tail = (len(FIRST) + 1, len(MERGED))
    for link_id, span in ((first, (0, len(FIRST))), (second, tail), (wiki, tail)):
        stored = await _stored(db_session, link_id)
        assert (stored.passage_number, stored.span_start, stored.span_end) == (1, *span), link_id
        assert (stored.end_passage_id, stored.span_dropped_at) == (None, None)
    assert await _quote(client, world, issue_quotes_path(_key(world, "First"))) == FIRST
    assert await _quote(client, world, issue_quotes_path(_key(world, "Second"))) == SECOND
    wiki_quotes = f"/api/v1/projects/{world.project.key}/wiki/{page.slug}/meeting-quotes/"
    assert await _quote(client, world, wiki_quotes) == SECOND


async def test_folded_whole_links_cover_the_words_of_both_passages(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    for name in ("Both", "Partly"):
        await add_issue(db_session, world, name)
    number = await _meeting(client, world, ("Alex Kim", FIRST), ("Nok Sriwan", SECOND))
    await _link(client, world, number, 1, _key(world, "Both"))
    await _link(client, world, number, 2, _key(world, "Both"))
    await _link(client, world, number, 1, _key(world, "Partly"))
    review = SECOND.index("review")
    await _link(client, world, number, 2, _key(world, "Partly"), span_start=review, span_end=review + 6)

    await _merge(client, world, number)

    by_target = {item["target_ref"]: item for item in await links(client, world, "author", number)}
    assert len(by_target) == 2
    both = by_target[_key(world, "Both")]
    # Both passages' words are the whole merged text: no span.
    assert (both["passage_number"], both["span_start"], both["span_end"]) == (1, None, None)
    assert await _quote(client, world, issue_quotes_path(_key(world, "Both"))) == MERGED
    # The first passage's words up to the end of the second's span.
    partly = by_target[_key(world, "Partly")]
    assert (partly["span_start"], partly["span_end"]) == (0, MERGED.index("review") + 6)
    assert await _quote(client, world, issue_quotes_path(_key(world, "Partly"))) == MERGED[: partly["span_end"]]


async def test_ranges_that_touch_the_merged_passages_stay_valid(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    names = ("EndsOnSecond", "StartsOnSecond", "Across", "EndsOnFirst")
    for name in names:
        await add_issue(db_session, world, name)
    number = await _meeting(
        client,
        world,
        ("Alex Kim", "Good morning."),
        ("Alex Kim", FIRST),
        ("Nok Sriwan", SECOND),
        ("Alex Kim", "Agreed."),
    )
    ids = {
        "EndsOnSecond": await _link(client, world, number, 1, _key(world, "EndsOnSecond"), end_number=3),
        "StartsOnSecond": await _link(client, world, number, 3, _key(world, "StartsOnSecond"), end_number=4),
        "Across": await _link(client, world, number, 2, _key(world, "Across"), end_number=3),
        "EndsOnFirst": await _link(client, world, number, 1, _key(world, "EndsOnFirst"), end_number=2),
    }

    await _merge(client, world, number, passage=2)

    conversation_id = (await _stored(db_session, ids["Across"])).conversation_id
    rows = await db_session.execute(
        select(Passage.number, Passage.id).where(Passage.conversation_id == conversation_id)
    )
    ids_by_number = {row.number: row.id for row in rows}
    assert sorted(ids_by_number) == [1, 2, 4]
    # A range starting on the second passage starts at its words, one ending on the first stops at its words.
    expected = {
        "EndsOnSecond": (1, 2, None, None),
        "StartsOnSecond": (2, 4, len(FIRST) + 1, None),
        "Across": (2, None, None, None),  # both passages of the range are the merged one: the whole of it
        "EndsOnFirst": (1, 2, None, len(FIRST)),
    }
    for name, (start, end, span_start, span_end) in expected.items():
        stored = await _stored(db_session, ids[name])
        assert (stored.passage_number, stored.end_passage_number) == (start, end), name
        assert stored.passage_id == ids_by_number[start], name
        assert stored.end_passage_id == (ids_by_number[end] if end is not None else None), name
        assert (stored.span_start, stored.span_end) == (span_start, span_end), name
    assert await _quote(client, world, issue_quotes_path(_key(world, "Across"))) == MERGED
    assert await _quote(client, world, issue_quotes_path(_key(world, "StartsOnSecond"))) == f"{SECOND} Agreed."
    assert await _quote(client, world, issue_quotes_path(_key(world, "EndsOnFirst"))) == f"Good morning. {FIRST}"


async def test_a_rule_link_on_the_second_passage_moves_without_a_span(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    await add_issue(db_session, world, "Said")
    key = _key(world, "Said")
    number = await _meeting(client, world, ("Alex Kim", "Status update."), ("Nok Sriwan", f"About {key}."))
    await rules.run(db_session)
    rule = (await links(client, world, "author", number))[0]
    assert (rule["passage_number"], rule["span_start"]) == (2, None)

    await _merge(client, world, number)

    found = await links(client, world, "author", number)
    assert [(f["id"], f["passage_number"], f["span_start"], f["span_end"]) for f in found] == [
        (rule["id"], 1, None, None)
    ]
    # The rule runs again over the merged passage and still finds the one link.
    await rules.run(db_session)
    assert len(await links(client, world, "author", number)) == 1


async def _store_text(db: AsyncSession, w: World, number: int, passage: int, text: str) -> None:
    """Store *text* as it is: edits and imports strip a passage's text, older or outside writes may not have."""
    conversation_id = await db.scalar(
        select(Meeting.conversation_id).where(Meeting.project_id == w.project.id, Meeting.number == number)
    )
    await db.execute(
        update(Passage).where(Passage.conversation_id == conversation_id, Passage.number == passage).values(text=text)
    )
    await db.commit()


async def test_spans_on_the_whitespace_the_merge_trims_keep_to_words(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    names = ("Trailing", "Leading", "Partly")
    for name in names:
        await add_issue(db_session, world, name)
    number = await _meeting(client, world, ("Alex Kim", FIRST), ("Nok Sriwan", SECOND))
    # Whitespace at the ends of the passages, which the merge trims at the join.
    await _store_text(db_session, world, number, 1, f"{FIRST}  ")
    await _store_text(db_session, world, number, 2, f"   {SECOND}")
    ids = {
        # Only the first passage's trailing whitespace, only the second's leading whitespace, and a span that
        # starts in that whitespace and runs into the first word.
        "Trailing": await _link(
            client, world, number, 1, _key(world, "Trailing"), span_start=len(FIRST), span_end=len(FIRST) + 2
        ),
        "Leading": await _link(client, world, number, 2, _key(world, "Leading"), span_start=0, span_end=2),
        "Partly": await _link(client, world, number, 2, _key(world, "Partly"), span_start=1, span_end=7),
    }

    resp = await _merge(client, world, number)
    assert resp.json()["passages"][0]["text"] == MERGED

    expected = {
        "Trailing": ((0, len(FIRST)), FIRST, True),
        "Leading": ((len(FIRST) + 1, len(MERGED)), SECOND, True),
        "Partly": ((len(FIRST) + 1, len(FIRST) + 5), "Then", False),
    }
    for name, (span, quote, dropped) in expected.items():
        stored = await _stored(db_session, ids[name])
        assert (stored.passage_number, stored.span_start, stored.span_end) == (1, *span), name
        assert (stored.span_dropped_at is not None) is dropped, name
        assert await _quote(client, world, issue_quotes_path(_key(world, name))) == quote, name


async def _conversation_id(db: AsyncSession, w: World, number: int) -> int:
    found = await db.scalar(
        select(Meeting.conversation_id).where(Meeting.project_id == w.project.id, Meeting.number == number)
    )
    return int(found or 0)


async def test_a_rule_link_without_detail_on_the_second_passage_takes_the_span_of_its_words(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """Not the issue-key rule's, so nothing makes it again from the text: it keeps quoting its words."""
    await add_issue(db_session, world, "Kept")
    number = await _meeting(client, world, ("Alex Kim", FIRST), ("Nok Sriwan", SECOND))
    conversation_id = await _conversation_id(db_session, world, number)
    link_id = await rule_link_without_detail(db_session, conversation_id, 2, world.issues["Kept"].id)

    await _merge(client, world, number)

    stored = await _stored(db_session, link_id)
    assert (stored.passage_number, stored.span_start, stored.span_end) == (1, len(FIRST) + 1, len(MERGED))


async def test_a_split_makes_a_rule_link_without_detail_a_range_of_both_parts(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Kept")
    number = await _meeting(client, world, ("Alex Kim", MERGED))
    conversation_id = await _conversation_id(db_session, world, number)
    link_id = await rule_link_without_detail(db_session, conversation_id, 1, world.issues["Kept"].id)

    resp = await call(
        client, world, "author", "POST", f"{world.base}{number}/passages/1/split/", json={"at": len(FIRST)}
    )
    assert resp.status_code == 200, resp.text
    second = resp.json()["passages"][1]["number"]

    stored = await _stored(db_session, link_id)
    assert (stored.passage_number, stored.end_passage_number, stored.span_start) == (1, second, None)
