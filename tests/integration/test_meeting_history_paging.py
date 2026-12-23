"""The meeting page's History tab, paged: 50 changes a page, latest first, with the passage filter.

The world is :mod:`tests.integration.meeting_world` (prefix ``MHP``). The
transcript is imported through REST; the many changes a pager needs are
written straight into the history (``passage_revisions.record``), each an
edit of a passage, so a test does not make sixty REST calls. Pages are read
as a browser reads them (session cookie).
"""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.services.passage_revisions import record
from specivo.core.utils import utcnow
from specivo.models.meeting import Meeting
from specivo.testing.sql_recorder import recorded_statements
from tests.integration.meeting_world import World, build_world, call, create_meeting
from tests.integration.test_meeting_review_pages import meeting_with_transcript, page, page_url

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Changes written on top of the import: more than one page of 50.
EDITS = 60


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MHP")


async def add_edits(db: AsyncSession, world: World, number: int, count: int = EDITS) -> None:
    """*count* text edits by the author, alternating passages 1 and 2; edit *i* reads "Draft <i>"."""
    meeting = await db.scalar(select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number))
    assert meeting is not None
    conversation = await conversations.get(db, meeting.conversation_id)
    start = utcnow()
    for i in range(1, count + 1):
        record(
            db,
            conversation,
            world.user("author"),
            "edit_text",
            at=start + timedelta(microseconds=i),
            passage_number=1 if i % 2 else 2,
            old_text=f"Draft {i - 1}",
            new_text=f"Draft {i}",
        )
        await db.flush()  # one at a time: the history's order is the order rows are written


def drafts(html: str) -> list[int]:
    """The edit numbers on the page, in the order shown (the number each row's diff adds)."""
    return [int(n) for n in re.findall(r'<ins class="sp-history-ins">.*?(\d+)</ins>', html, re.S)]


def history(world: World, number: int, query: str = "") -> str:
    return page_url(world, number) + "?tab=history" + (f"&{query}" if query else "")


async def test_the_first_page_shows_the_latest_fifty_and_the_second_the_older_ones(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting_with_transcript(client, world)
    await add_edits(db_session, world, number)
    total = EDITS + 1  # the import is a change too

    first = (await page(client, world, "member", history(world, number))).text
    assert drafts(first) == list(range(EDITS, EDITS - 50, -1))
    assert f"1–50 of {total}" in first and "Page 1 of 2" in first
    assert "The latest" not in first
    assert '<div class="sp-history-pager" hx-boost="true" data-testid="history-pager">' in first
    pager = first[first.index('data-testid="history-pager"') :]
    assert f'href="{page_url(world, number)}?tab=history&amp;page=2"' in pager

    second = (await page(client, world, "member", history(world, number, "page=2"))).text
    assert drafts(second) == list(range(EDITS - 50, 0, -1))
    assert re.findall(r'data-testid="history-row" data-action="(\w+)"', second)[-1] == "import"
    assert f"51–{total} of {total}" in second and "Page 2 of 2" in second
    assert f'href="{page_url(world, number)}?tab=history" class="sp-page-link" rel="prev"' in second
    # The swap target and what it selects: the panel, kept out of htmx's history cache.
    assert '<div id="sp-meeting-history-panel" hx-target="this" hx-select="#sp-meeting-history-panel"' in second
    assert 'hx-history="false"' in second

    past = await page(client, world, "member", history(world, number, "page=9"))
    assert past.status_code == 200
    assert 'data-testid="pagination-past-end"' in past.text and "meeting-history-empty" not in past.text
    assert drafts(past.text) == []
    for bad in ("0", "-1", "x", "100001"):
        assert (await page(client, world, "member", history(world, number, f"page={bad}"))).status_code == 422


async def test_a_short_history_has_no_pager(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    number = await meeting_with_transcript(client, world)
    await add_edits(db_session, world, number, count=3)
    html = (await page(client, world, "member", history(world, number))).text
    assert drafts(html) == [3, 2, 1]
    assert 'data-testid="history-pager"' not in html


async def test_fifty_changes_fit_one_page_and_the_fifty_first_starts_a_second(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting_with_transcript(client, world)
    await add_edits(db_session, world, number, count=49)  # with the import: exactly 50
    html = (await page(client, world, "member", history(world, number))).text
    assert len(re.findall(r'data-testid="history-row"', html)) == 50
    assert 'data-testid="history-pager"' not in html

    await add_edits(db_session, world, number, count=1)
    first = (await page(client, world, "member", history(world, number))).text
    assert "1–50 of 51" in first and "Page 1 of 2" in first
    assert re.search(r"data-sp-history-heading>Transcript history</h2>", first)
    second = (await page(client, world, "member", history(world, number, "page=2"))).text
    assert re.findall(r'data-testid="history-row" data-action="(\w+)"', second) == ["import"]
    assert '<span class="sp-visually-hidden">, page 2 of 2</span></h2>' in second


async def test_the_passage_filter_pages_and_its_links_keep_it(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting_with_transcript(client, world)
    await add_edits(db_session, world, number, count=110)  # 55 edits of passage 1, plus the import

    first = (await page(client, world, "member", history(world, number, "passage=1"))).text
    assert "Changes to passage 1" in first
    assert drafts(first) == list(range(109, 9, -2))
    assert f'href="{page_url(world, number)}?tab=history&amp;passage=1&amp;page=2"' in first

    second = (await page(client, world, "member", history(world, number, "passage=1&page=2"))).text
    assert "Changes to passage 1" in second
    assert drafts(second) == [9, 7, 5, 3, 1]
    assert "51–55 of 55" in second
    assert f'href="{page_url(world, number)}?tab=history&amp;passage=1" class="sp-page-link" rel="prev"' in second

    past = (await page(client, world, "member", history(world, number, "passage=1&page=5"))).text
    assert 'data-testid="pagination-past-end"' in past and "No changes to this passage." not in past
    assert f'href="{page_url(world, number)}?tab=history&amp;passage=1&amp;page=2"' in past


async def test_a_reader_who_may_not_open_the_meeting_gets_the_same_404_on_every_page(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    hidden = await create_meeting(
        client,
        world,
        title="Board review",
        visibility="participants",
        participants=[{"user_id": world.user("author").id}],
    )
    number = int(hidden["number"])
    files = {"file": ("call.vtt", b"WEBVTT\n\n00:00:00.000 --> 00:00:04.000\n<v Alex Kim>Hello.</v>\n", "text/vtt")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/transcript/", files=files)
    assert resp.status_code == 201, resp.text
    await add_edits(db_session, world, number)

    assert drafts((await page(client, world, "author", history(world, number, "page=2"))).text) == list(
        range(10, 0, -1)
    )
    first = await page(client, world, "member", history(world, number))
    second = await page(client, world, "member", history(world, number, "page=2"))
    filtered = await page(client, world, "member", history(world, number, "passage=1&page=2"))
    assert first.status_code == second.status_code == filtered.status_code == 404
    assert second.text == first.text == filtered.text
    # A bad page is refused before the meeting is looked up: the same 422 as for a meeting one may open.
    assert (await page(client, world, "member", history(world, number, "page=x"))).status_code == 422
    assert "Draft" not in second.text


async def test_every_page_costs_the_same_queries(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    number = await meeting_with_transcript(client, world)
    await add_edits(db_session, world, number)
    counts = []
    for query in ("", "page=2"):
        with recorded_statements(db_session) as statements:
            resp = await page(client, world, "member", history(world, number, query))
        assert resp.status_code == 200
        revision_reads = [s for s in statements if "passage_revisions" in s and s.lstrip().upper().startswith("SELECT")]
        # One count and one page, whichever page (no counting query to find where the latest start).
        # A viewer: no quote-copies check, the managers' only other read near the history.
        assert len(revision_reads) == 2, revision_reads
        counts.append(len(statements))
    assert counts[0] == counts[1]
