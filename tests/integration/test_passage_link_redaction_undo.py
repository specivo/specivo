"""Passage links after an administrator undoes a redaction: each quotes the words it quoted before the redaction.

A redaction widens a link span that touched the hidden words to cover the
placeholder and moves the spans after it; the undo puts the words back and
carries the spans along as an edit does. A link whose span was the hidden
words themselves has nothing left to point at after the undo: it covers the
whole passage again, and says when its span was dropped.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.excerpt import ExcerptPart
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting
from tests.integration.passage_link_helpers import (
    import_transcript,
    issue_quotes_path,
    link,
    passages,
    session_headers,
    stored_part,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

OPENING = "Open line. We ship the rollout on Friday."
SECRET_TEXT = "Open line. The code is 4417 9902. Close line."
CLOSING = "Agreed, see you then."
SECRET = "4417 9902"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "PLU")


def _key(w: World, name: str) -> str:
    return f"{w.project.key}-{w.issues[name].sequence_number}"


async def _quote(client: AsyncClient, w: World, name: str) -> str:
    resp = await call(client, w, "author", "GET", issue_quotes_path(_key(w, name)))
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert len(items) == 1, items
    return str(items[0]["text"])


async def _link(client: AsyncClient, w: World, number: int, passage: int, name: str, **body: object) -> int:
    resp = await link(client, w, "author", number, passage, _key(w, name), **body)
    assert resp.status_code == 201, resp.text
    return int(resp.json()["id"])


def _shape(part: ExcerptPart) -> tuple[int, int | None, int | None, int | None]:
    return (part.passage_number, part.end_passage_number, part.span_start, part.span_end)


async def _undone_world(
    client: AsyncClient, w: World, db: AsyncSession, links: dict[str, dict[str, object]]
) -> tuple[int, dict[str, int], dict[str, str]]:
    """A meeting redacted at the secret of passage 2 with *links* on it; returns the number, link ids, quotes."""
    for name in links:
        await add_issue(db, w, name)
    number = int((await create_meeting(client, w))["number"])
    cues = (("Alex Kim", OPENING), ("Alex Kim", SECRET_TEXT), ("Alex Kim", CLOSING))
    resp = await import_transcript(client, w, number, *cues)
    assert resp.status_code == 201, resp.text
    ids = {
        name: await _link(client, w, number, int(body.pop("passage", 2)), name, **body) for name, body in links.items()
    }
    return number, ids, {name: await _quote(client, w, name) for name in links}


async def _redact_and_undo(client: AsyncClient, w: World, number: int) -> None:
    start = SECRET_TEXT.index(SECRET)
    two = (await passages(client, w, number))[2]
    resp = await client.post(
        f"{w.base}{number}/passages/2/redact/",
        json={"start": start, "end": start + len(SECRET), "lock_version": two["lock_version"]},
        headers=await session_headers(client, w, "author"),
    )
    assert resp.status_code == 200, resp.text
    listed = await call(client, w, "author", "GET", f"{w.base}{number}/redactions/")
    redaction_id = listed.json()["items"][0]["id"]
    resp = await client.post(
        f"{w.base}{number}/redactions/{redaction_id}/undo/",
        json={"confirm": True},
        headers=await session_headers(client, w, "admin"),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["span_placed"] is True


async def test_links_quote_the_same_words_after_an_undo_as_before_the_redaction(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    close = SECRET_TEXT.index("Close")
    number, ids, before = await _undone_world(
        client,
        world,
        db_session,
        {
            "Whole": {},
            "After": {"span_start": close},
            "Before": {"span_end": SECRET_TEXT.index("The")},
            "Range": {"passage": 1, "end_number": 3, "span_start": OPENING.index("rollout"), "span_end": 6},
        },
    )
    shapes = {name: _shape(await stored_part(db_session, link_id)) for name, link_id in ids.items()}
    assert before["After"] == "Close line."

    await _redact_and_undo(client, world, number)

    for name, link_id in ids.items():
        part = await stored_part(db_session, link_id)
        assert _shape(part) == shapes[name], name
        assert part.span_dropped_at is None, name
        assert await _quote(client, world, name) == before[name], name


async def test_a_link_that_quoted_only_the_hidden_words_covers_the_whole_passage_after_an_undo(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    secret = SECRET_TEXT.index(SECRET)
    number, ids, before = await _undone_world(
        client, world, db_session, {"Only": {"span_start": secret, "span_end": secret + len(SECRET)}}
    )
    assert before["Only"] == SECRET

    await _redact_and_undo(client, world, number)

    part = await stored_part(db_session, ids["Only"])
    assert _shape(part) == (2, None, None, None)
    assert part.span_dropped_at is not None
    assert await _quote(client, world, "Only") == SECRET_TEXT
