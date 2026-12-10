"""Passage link spans after a text edit (``PATCH .../passages/{n}/``): carried with their words, or dropped.

Driven over REST as non-admin users with API keys (``meeting_world``), as the
other passage link tests. The pure rule is in ``tests/unit/test_transcript_span_remap.py``.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import REDACTED_PLACEHOLDER
from specivo.models.passage_link import PassageLink
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting
from tests.integration.passage_link_helpers import (
    RuleRuns,
    import_transcript,
    issue_quotes_path,
    link,
    links,
    passages,
    session_headers,
    stored_part,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "SPN")


@pytest.fixture
def rules(monkeypatch: pytest.MonkeyPatch) -> RuleRuns:
    return RuleRuns(monkeypatch)


async def _meeting(client: AsyncClient, w: World, *texts: str) -> int:
    number = int((await create_meeting(client, w))["number"])
    resp = await import_transcript(client, w, number, *(("Alex Kim", text) for text in texts))
    assert resp.status_code == 201, resp.text
    return number


def _key(w: World, name: str) -> str:
    return f"{w.project.key}-{w.issues[name].sequence_number}"


async def _span_link(client: AsyncClient, w: World, number: int, name: str, text: str, words: str) -> None:
    start = text.index(words)
    resp = await link(client, w, "author", number, 1, _key(w, name), span_start=start, span_end=start + len(words))
    assert resp.status_code == 201, resp.text


async def _edit(client: AsyncClient, w: World, number: int, text: str, who: str = "author") -> Response:
    one = (await passages(client, w, number))[1]
    body = {"lock_version": one["lock_version"], "text": text}
    return await call(client, w, who, "PATCH", f"{w.base}{number}/passages/1/", json=body)


async def _quote(client: AsyncClient, w: World, name: str) -> str:
    resp = await call(client, w, "author", "GET", issue_quotes_path(_key(w, name)))
    assert resp.status_code == 200, resp.text
    return str(resp.json()["items"][0]["text"])


async def _by_target(client: AsyncClient, w: World, number: int) -> dict[str, dict]:
    return {item["target_ref"]: item for item in await links(client, w, "author", number)}


async def test_spans_follow_their_words_or_fall_back_to_the_whole_passage(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    for name in ("Kept", "Changed", "Cut"):
        await add_issue(db_session, world, name)
    text = "We ship the rollout on Friday, then review the dashboards."
    number = await _meeting(client, world, text)
    await _span_link(client, world, number, "Kept", text, "ship the rollout")
    await _span_link(client, world, number, "Changed", text, "on Friday")
    await _span_link(client, world, number, "Cut", text, "review the dashboards")

    # Text added before the kept span, a word of the second changed, the end of the passage cut off.
    edited = "Okay. We ship the rollout on Monday."
    resp = await _edit(client, world, number, edited)
    assert resp.status_code == 200, resp.text
    assert resp.json()["passages"][0]["text"] == edited

    found = await _by_target(client, world, number)
    kept = found[_key(world, "Kept")]
    assert edited[kept["span_start"] : kept["span_end"]] == "ship the rollout"
    assert kept["span_dropped_at"] is None
    for name in ("Changed", "Cut"):
        dropped = found[_key(world, name)]
        assert (dropped["span_start"], dropped["span_end"]) == (None, None)
        assert dropped["span_dropped_at"] is not None
    # The quotes read the new text: the span's words, or the whole passage.
    assert await _quote(client, world, "Kept") == "ship the rollout"
    assert await _quote(client, world, "Changed") == edited
    assert await _quote(client, world, "Cut") == edited

    # A speaker change alone leaves spans alone.
    one = (await passages(client, world, number))[1]
    resp = await call(
        client, world, "author", "PATCH", f"{world.base}{number}/passages/1/",
        json={"lock_version": one["lock_version"], "speaker": "Nok Sriwan"},
    )  # fmt: skip
    assert resp.status_code == 200, resp.text
    assert (await _by_target(client, world, number))[_key(world, "Kept")]["span_start"] == kept["span_start"]


async def test_thai_spans_stay_on_whole_characters_after_an_edit(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    for name in ("Meeting", "Monday"):
        await add_issue(db_session, world, name)
    text = "ประชุมวันศุกร์ ส่งงานวันจันทร์"
    number = await _meeting(client, world, text)
    await _span_link(client, world, number, "Meeting", text, "ประชุม")
    await _span_link(client, world, number, "Monday", text, "ส่งงาน")

    # A greeting before, and a tone mark on the second span's last letter ("งาน" becomes "ง่าน"): its words changed.
    edited = "สวัสดีครับ ประชุมวันศุกร์ ส่งง่านวันจันทร์"
    assert (await _edit(client, world, number, edited)).status_code == 200
    found = await _by_target(client, world, number)
    meeting = found[_key(world, "Meeting")]
    assert edited[meeting["span_start"] : meeting["span_end"]] == "ประชุม"
    assert found[_key(world, "Monday")]["span_start"] is None
    assert await _quote(client, world, "Meeting") == "ประชุม"
    assert await _quote(client, world, "Monday") == edited


async def test_spans_near_a_redaction_never_quote_hidden_text(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    for name in ("Code", "Close"):
        await add_issue(db_session, world, name)
    text = "Open line. The code is 4417 9902. Close line."
    number = await _meeting(client, world, text)
    secret = text.index("4417")
    await _span_link(client, world, number, "Code", text, "code is 4417")
    await _span_link(client, world, number, "Close", text, "Close line.")
    one = (await passages(client, world, number))[1]
    resp = await client.post(
        f"{world.base}{number}/passages/1/redact/",
        json={"start": secret, "end": secret + 9, "lock_version": one["lock_version"]},
        headers=await session_headers(client, world, "author"),
    )
    assert resp.status_code == 200, resp.text
    redacted = resp.json()["passages"][0]["text"]
    assert redacted == f"Open line. The code is {REDACTED_PLACEHOLDER}. Close line."
    assert await _quote(client, world, "Code") == f"code is {REDACTED_PLACEHOLDER}"

    # An edit next to the placeholder: the span keeps covering it whole, and no quote holds the hidden words.
    edited = f"Opening line. The code is {REDACTED_PLACEHOLDER}! Close line now."
    assert (await _edit(client, world, number, edited)).status_code == 200
    assert await _quote(client, world, "Code") == f"code is {REDACTED_PLACEHOLDER}"
    assert await _quote(client, world, "Close") == edited  # "Close line." is no longer said: the whole passage
    # A stored span whose edge sits inside the placeholder is widened over it by the next edit.
    link_id = await db_session.scalar(
        select(PassageLink.id).where(PassageLink.target_issue_id == world.issues["Code"].id)
    )
    assert link_id is not None
    row = await stored_part(db_session, link_id)
    inside = edited.index(REDACTED_PLACEHOLDER) + 3
    row.span_start, row.span_end = inside, inside + 4
    await db_session.commit()
    again = edited.replace("Opening", "First")
    assert (await _edit(client, world, number, again)).status_code == 200
    assert await _quote(client, world, "Code") == REDACTED_PLACEHOLDER
    for name in ("Code", "Close"):
        assert "4417" not in await _quote(client, world, name)


async def test_rule_links_are_checked_again_after_an_edit_and_spanned_links_stay_held(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    for name in ("Said", "Spanned"):
        await add_issue(db_session, world, name)
    said = _key(world, "Said")
    text = f"We should close {said} and then plan the release."
    number = await _meeting(client, world, text, "Fine.")
    await rules.run(db_session)
    await _span_link(client, world, number, "Spanned", text, "plan the release")
    found = await _by_target(client, world, number)
    assert found[said]["provenance"]["origin"] == "rule" and found[said]["span_start"] is None

    # The key leaves the text and the span's words change: the unconfirmed rule link goes with the rule run,
    # the deliberate link stays, now on the whole passage, and still blocks a delete.
    resp = await _edit(client, world, number, "We should plan a smaller release.")
    assert resp.status_code == 200, resp.text
    assert await rules.run(db_session) == [(0, 1)]
    found = await _by_target(client, world, number)
    assert list(found) == [_key(world, "Spanned")]
    assert found[_key(world, "Spanned")]["span_start"] is None
    resp = await call(client, world, "author", "DELETE", f"{world.base}{number}/passages/1/")
    assert resp.status_code == 409


async def test_a_confirmed_rule_link_stays_when_its_key_is_edited_out(
    client: AsyncClient, world: World, db_session: AsyncSession, rules: RuleRuns
) -> None:
    await add_issue(db_session, world, "Confirmed")
    key = _key(world, "Confirmed")
    number = await _meeting(client, world, f"Look at {key} today.")
    await rules.run(db_session)
    made = (await links(client, world, "author", number))[0]
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/passage-links/{made['id']}/confirm/")
    assert resp.status_code == 200, resp.text
    assert (await _edit(client, world, number, "Look at it today.")).status_code == 200
    assert await rules.run(db_session) == [(0, 0)]
    found = await links(client, world, "author", number)
    assert [(item["target_ref"], item["provenance"]["confirmation"]) for item in found] == [(key, "agent_confirmed")]


async def test_an_edit_that_changes_every_linked_word_is_not_refused(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    await add_issue(db_session, world, "Anything")
    text = "Every word here is linked."
    number = await _meeting(client, world, text)
    await _span_link(client, world, number, "Anything", text, "Every word here is linked.")
    resp = await _edit(client, world, number, "Nothing is the same.")
    assert resp.status_code == 200, resp.text
    assert (await _by_target(client, world, number))[_key(world, "Anything")]["span_start"] is None
