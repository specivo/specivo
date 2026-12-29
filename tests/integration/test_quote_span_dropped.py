"""Quotes and links say when a transcript edit dropped the span of the words they pointed at.

A text edit that changes a linked word drops the link's span (the link then
covers the whole passage, ``span_dropped_at`` records when). The quotes of the
linked issue and page (REST, the MCP ``Meetings:`` lines, the Conversations block)
and the link in the transcript's citation panel say so; a quote whose span
held, or a link without a span, says nothing. Readers who may not open the
meeting still get nothing at all.

The world is :mod:`tests.integration.meeting_outcomes_world` (prefix ``QSD``).
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.services import acting_principal
from specivo.services.auth_service import _make_access_token
from tests.integration.meeting_outcomes_world import CUES, SECRET, build_outcomes_world, meeting
from tests.integration.meeting_world import World, add_issue, call
from tests.integration.passage_link_helpers import issue_quotes_path, link, passages

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Passage 2 of the world's transcript, and the words a span links in it.
PHRASE = CUES[1][1]
WORDS = "hosted export"
#: Passage 2 after an edit that changes a word of WORDS.
EDITED = "We go with the managed export for the first release."
NOTE = "The quoted words changed in a transcript edit; showing the whole passage"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_outcomes_world(db_session, "QSD")


def issue_key(w: World, name: str) -> str:
    return f"{w.project.key}-{w.issues[name].sequence_number}"


async def _html(client: AsyncClient, w: World, who: str, url: str) -> str:
    """*url* as a browser reads it (session cookie)."""
    cookies = {"access_token": _make_access_token(w.user(who), get_settings())}
    resp = await client.get(url, cookies=cookies, follow_redirects=False)
    assert resp.status_code == 200, (who, url, resp.status_code)
    return resp.text


def _block_url(ref: str) -> str:
    return f"/partials/issues/{ref}/conversation-quotes/"


async def _span(client: AsyncClient, w: World, number: int, target: str, words: str = WORDS) -> None:
    start = PHRASE.index(words)
    resp = await link(client, w, "author", number, 2, target, span_start=start, span_end=start + len(words))
    assert resp.status_code == 201, resp.text


async def _edit(client: AsyncClient, w: World, number: int, text: str) -> None:
    two = (await passages(client, w, number))[2]
    body = {"lock_version": two["lock_version"], "text": text}
    resp = await call(client, w, "author", "PATCH", f"{w.base}{number}/passages/2/", json=body)
    assert resp.status_code == 200, resp.text


async def _one_quote(client: AsyncClient, w: World, who: str, path: str) -> dict:
    resp = await call(client, w, who, "GET", path)
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert len(items) == 1, items
    return dict(items[0])


async def test_rest_quotes_carry_span_dropped_at_only_after_an_edit_dropped_the_span(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    from specivo.services.wiki_service import WikiService

    for name in ("Dropped", "Kept", "Whole"):
        await add_issue(db_session, world, name)
    wiki_page, _content = await WikiService().create_page(
        db_session, world.project.id, "Export notes", "Notes", world.user("manager")
    )
    await db_session.commit()
    number = await meeting(client, world, restricted=True)
    await _span(client, world, number, issue_key(world, "Dropped"))
    await _span(client, world, number, f"wiki:{world.project.key}/{wiki_page.slug}")
    await _span(client, world, number, issue_key(world, "Kept"), words="for the first release")
    assert (await link(client, world, "author", number, 2, issue_key(world, "Whole"))).status_code == 201
    wiki_path = f"/api/v1/projects/{world.project.key}/wiki/{wiki_page.slug}/conversation-quotes/"

    before = await _one_quote(client, world, "participant", issue_quotes_path(issue_key(world, "Dropped")))
    assert before["text"] == WORDS and before["span_dropped_at"] is None

    await _edit(client, world, number, EDITED)

    # ``participant`` (Viewer) may not read the wiki: ``author``, a participant too, reads the page's quotes.
    for who, path in (("participant", issue_quotes_path(issue_key(world, "Dropped"))), ("author", wiki_path)):
        quote = await _one_quote(client, world, who, path)
        assert quote["span_dropped_at"] is not None, quote
        assert quote["text"] == EDITED
    kept = await _one_quote(client, world, "participant", issue_quotes_path(issue_key(world, "Kept")))
    assert (kept["text"], kept["span_dropped_at"]) == ("for the first release", None)
    whole = await _one_quote(client, world, "participant", issue_quotes_path(issue_key(world, "Whole")))
    assert (whole["text"], whole["span_dropped_at"]) == (EDITED, None)

    # Visibility is unchanged: a member who may not open the restricted meeting gets no quote and a count of 0.
    for path in (issue_quotes_path(issue_key(world, "Dropped")), wiki_path):
        resp = await call(client, world, "member", "GET", path)
        assert resp.status_code == 200, resp.text
        assert resp.json()["items"] == [] and resp.json()["total_count"] == 0


async def _pack_citation(client: AsyncClient, w: World, ref: str) -> dict:
    """The citation of the one ``passages`` item of *ref*'s context pack, as ``participant`` reads it."""
    resp = await call(client, w, "participant", "GET", "/api/v1/context-pack/", params={"ref": ref})
    assert resp.status_code == 200, resp.text
    items = next(s for s in resp.json()["sections"] if s["name"] == "passages")["items"]
    assert len(items) == 1, items
    return dict(items[0]["citation"])


async def test_mcp_lines_and_the_context_pack_flag_the_quote_whose_span_an_edit_dropped(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    from specivo.mcp.tools.links import _link_lines
    from specivo.testing.untrusted import split_marked

    await add_issue(db_session, world, "Export")
    issue = world.issues["Export"]
    number = await meeting(client, world, restricted=True)
    await _span(client, world, number, issue_key(world, "Export"))
    anchor = f"meeting:{world.project.key}/{number}#p2"
    participant = world.user("participant")

    shown = split_marked("\n".join(await _link_lines(db_session, participant, ("issue", issue.id))))
    assert not any(line.startswith("Span dropped:") for line in shown.outside), shown.outside
    assert (await _pack_citation(client, world, issue_key(world, "Export")))["span_dropped"] is False

    await _edit(client, world, number, EDITED)

    shown = split_marked("\n".join(await _link_lines(db_session, participant, ("issue", issue.id))))
    notes = [line for line in shown.outside if line.startswith("Span dropped:")]
    assert len(notes) == 1 and anchor in notes[0] and "showing the whole passage" in notes[0], shown.outside
    quotes = [b for b in shown.blocks if b.label == "conversation quotes"]
    assert len(quotes) == 1 and EDITED in "\n".join(quotes[0].lines)
    assert (await _pack_citation(client, world, issue_key(world, "Export")))["span_dropped"] is True

    # The agent bound by a person who may not open the meeting: no line, no note, no quote.
    reader = world.user("agent")
    with acting_principal.as_account(reader):
        lines = "\n".join(await _link_lines(db_session, reader, ("issue", issue.id)))
    for text in ("Span dropped", anchor, SECRET, EDITED):
        assert text not in lines, (text, lines)


async def test_the_meetings_block_and_the_citation_panel_show_the_note(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    for name in ("Dropped", "Kept"):
        await add_issue(db_session, world, name)
    number = await meeting(client, world, restricted=True)
    await _span(client, world, number, issue_key(world, "Dropped"))
    await _span(client, world, number, issue_key(world, "Kept"), words="for the first release")
    transcript = f"/projects/{world.project.key}/meetings/{number}/transcript/?numbers=2"

    block = await _html(client, world, "participant", _block_url(issue_key(world, "Dropped")))
    assert 'data-testid="conversation-quote"' in block and 'data-testid="quote-span-dropped"' not in block
    assert 'data-testid="citation-span-dropped"' not in await _html(client, world, "author", transcript)

    await _edit(client, world, number, EDITED)

    block = await _html(client, world, "participant", _block_url(issue_key(world, "Dropped")))
    assert 'data-testid="quote-span-dropped"' in block and NOTE in block
    kept = await _html(client, world, "participant", _block_url(issue_key(world, "Kept")))
    assert 'data-testid="conversation-quote"' in kept and 'data-testid="quote-span-dropped"' not in kept

    panel = await _html(client, world, "author", transcript)
    rows = panel.split('data-testid="citation-link"')[1:]
    by_ref = {row.split('data-ref="', 1)[1].split('"', 1)[0]: row for row in rows}
    assert 'data-testid="citation-span-dropped"' in by_ref[issue_key(world, "Dropped")]
    assert 'data-testid="citation-span-dropped"' not in by_ref[issue_key(world, "Kept")]

    # Still nothing at all for a member who may not open the meeting.
    assert await _html(client, world, "member", _block_url(issue_key(world, "Dropped"))) == ""
