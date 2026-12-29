"""An erasure starts as its preview showed it: what makes a preview out of date, and what does not.

Out of date: other passages (as many of them too), another conversation, words
of somebody else, a new warning. Not: what the person writes meanwhile in a
chat of the preview, or anything somebody else writes there.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.erasure import ErasureBlock
from specivo.conversations.models.passage import Passage
from specivo.models.meeting import ExternalParticipant
from specivo.services import conversation_erasure
from specivo.testing.no_ai import AiGuard
from tests.integration.conversation_search_world import meeting_row, meeting_with
from tests.integration.erasure_world import account, confirm, legacy_transcript_replacement, preview, report
from tests.integration.ingest_world import chat_url, connect, message, sent, stored
from tests.integration.meeting_world import World, call, forget_audit_throttle
from tests.integration.request_world import build_request_world, with_staff

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

DANA = {"external_user_id": "501", "display_name": "Dana Wong"}
SAM = {"external_user_id": "777", "display_name": "Sam Lee"}


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_request_world(db_session, "ERF")


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    made = await with_staff(client, db_session, world)
    await sent(client, world, made, message("m1", "One", minute=1), message("m2", "Two", minute=2, sender=SAM))
    return made


async def _changed(client: AsyncClient, world: World, db: AsyncSession, shown: dict) -> dict:
    """The new preview of a confirmation that was refused, with nothing started."""
    refused = await confirm(client, world, shown["id"], fingerprint=shown["fingerprint"])
    error = refused.json()["errors"][0]
    assert (refused.status_code, error["code"]) == (409, "preview_changed"), refused.text
    fresh = error["details"]["preview"]
    assert (fresh["id"], fresh["status"]) == (shown["id"], "preview")
    assert fresh["fingerprint"] != shown["fingerprint"]
    assert (await report(client, world, shown["id"]))["status"] == "preview"
    assert await db.scalar(select(func.count()).select_from(ErasureBlock)) == 0
    return fresh


async def _starts(client: AsyncClient, world: World, shown: dict) -> None:
    started = await confirm(client, world, shown["id"], fingerprint=shown["fingerprint"])
    assert started.status_code == 202, started.text


# ---------------------------------------------------------------------------
# A chat
# ---------------------------------------------------------------------------


async def test_a_person_who_goes_on_writing_can_be_erased(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    shown = await preview(client, world, accounts=[account(source, "501")])
    later = [message(f"n{n}", f"More {n}", minute=n) for n in range(3, 6)]
    await sent(client, world, source, *later, message("n9", "Fine", minute=9, sender=SAM))
    await _starts(client, world, shown)
    await conversation_erasure.run(db_session)
    texts = [row.text for row in await stored(db_session, source)]
    assert texts == ["[erased]", "Two", "[erased]", "[erased]", "[erased]", "Fine"]


@pytest.mark.parametrize("known", [True, False], ids=["before", "after"])
async def test_the_message_of_somebody_else_that_became_the_persons(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, known: bool
) -> None:
    """The bot corrects the sender: of a message the preview knew of, and of one that came after it."""
    external_id, minute = ("m2", 2) if known else ("m3", 3)
    shown = await preview(client, world, accounts=[account(source, "501")])
    if not known:
        await sent(client, world, source, message("m3", "Three", minute=3, sender=SAM))
    await sent(client, world, source, message(external_id, "Corrected", minute=minute, sender=DANA, version=2))
    fresh = await _changed(client, world, db_session, shown)
    assert fresh["passage_count"] == 2
    await _starts(client, world, fresh)


async def test_another_chat_needs_a_new_preview(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    shown = await preview(client, world, accounts=[account(source, "501")])
    await connect(client, world, source, chat_id="-100777")
    url = chat_url(source, "events/", chat_id="-100777")
    there = await call(client, world, "bot", "POST", url, json={"events": [message("o1", "Elsewhere")]})
    assert there.status_code == 200, there.text
    fresh = await _changed(client, world, db_session, shown)
    assert fresh["conversation_count"] == 2
    await _starts(client, world, fresh)


@pytest.mark.parametrize("made_up", ["", "x", "0" * 64, "0" * 64 + ".", "0" * 64 + ".1:2,", "a:b", "too far"])
async def test_a_made_up_fingerprint_starts_nothing(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, made_up: str
) -> None:
    shown = await preview(client, world, accounts=[account(source, "501")])
    if made_up == "too far":  # more than a message number can be, of a chat that is there
        [chat] = shown["fingerprint"].partition(".")[2].split(",")
        made_up = f"{'0' * 64}.{chat.split(':')[0]}:9999999999"
    fresh = (await confirm(client, world, shown["id"], fingerprint=made_up)).json()["errors"][0]
    assert fresh["code"] == "preview_changed"
    # Nothing changed, so it is the same one again.
    assert fresh["details"]["preview"]["fingerprint"] == shown["fingerprint"]


# ---------------------------------------------------------------------------
# A meeting
# ---------------------------------------------------------------------------


class _Call:
    """A meeting where Dana, an external participant, said passages 1, 3 and 5, and Sam 2 and 4."""

    def __init__(self, client: AsyncClient, db: AsyncSession, world: World, number: int, guest: int) -> None:
        self.client, self.db, self.world, self.number, self.guest = client, db, world, number, guest

    async def author(self, method: str, path: str, **kwargs: object) -> Response:
        resp = await call(self.client, self.world, "author", method, f"{self.world.base}{self.number}/{path}", **kwargs)
        assert resp.status_code in (200, 201), resp.text
        return resp

    async def give(self, passage: int, label: str) -> None:
        """An edit gives the passage to the speaker with this label."""
        chat = await meeting_row(self.db, self.world, self.number)
        row = await self.db.scalar(
            select(Passage)
            .where(Passage.conversation_id == chat.id, Passage.number == passage)
            .execution_options(populate_existing=True)
        )
        assert row is not None
        await self.author("PATCH", f"passages/{passage}/", json={"speaker": label, "lock_version": row.lock_version})

    async def shown(self) -> dict:
        return await preview(self.client, self.world, external_participant_ids=[self.guest])


@pytest.fixture
async def meeting(client: AsyncClient, world: World, db_session: AsyncSession) -> _Call:
    cues = [("Dana", "One"), ("Sam Lee", "Two"), ("Dana", "Three"), ("Sam Lee", "Four"), ("Dana", "Five")]
    number = await meeting_with(client, world, *cues)
    guest = ExternalParticipant(project_id=world.project.id, name="Dana Wong")
    db_session.add(guest)
    await db_session.commit()
    made = _Call(client, db_session, world, number, guest.id)
    speakers = (await made.author("GET", "speakers/")).json()["items"]
    dana = next(s["id"] for s in speakers if s["label"] == "Dana")
    await made.author("PATCH", f"speakers/{dana}/", json={"external_participant_id": guest.id})
    return made


async def _refreshed(meeting: _Call, shown: dict) -> dict:
    fresh = await _changed(meeting.client, meeting.world, meeting.db, shown)
    await _starts(meeting.client, meeting.world, fresh)
    return fresh["conversations"][0]


async def test_as_many_other_passages_are_not_the_same(meeting: _Call) -> None:
    """Passage 3 went to Sam, and then 1 instead of it: every number of the preview is as it was."""
    await meeting.give(3, "Sam Lee")
    shown = await meeting.shown()
    await meeting.give(3, "Dana")
    await meeting.give(1, "Sam Lee")
    row = await _refreshed(meeting, shown)
    assert row == shown["conversations"][0]
    assert (row["passages"], row["given_away"]) == (2, 1)


async def test_words_of_somebody_else_merged_in(meeting: _Call) -> None:
    shown = await meeting.shown()
    await meeting.author("POST", "passages/1/merge/", json={"force": True})
    assert (await _refreshed(meeting, shown))["merged_in"] == 1


async def test_a_speaker_nobody_knows(meeting: _Call) -> None:
    speakers = (await meeting.author("GET", "speakers/")).json()["items"]
    sam = next(s["id"] for s in speakers if s["label"] == "Sam Lee")
    member = meeting.world.user("member").id
    await meeting.author("PATCH", f"speakers/{sam}/", json={"user_id": member})
    shown = await meeting.shown()
    assert shown["conversations"][0]["unmapped_speakers"] == 0
    await meeting.author("PATCH", f"speakers/{sam}/", json={"user_id": None})
    assert (await _refreshed(meeting, shown))["unmapped_speakers"] == 1


async def test_the_history_of_a_replaced_transcript(meeting: _Call, monkeypatch: pytest.MonkeyPatch) -> None:
    await meeting.give(3, "Sam Lee")
    await meeting.give(3, "Dana")
    gone = await call(
        meeting.client, meeting.world, "author", "DELETE", f"{meeting.world.base}{meeting.number}/passages/4/"
    )
    assert gone.status_code in (200, 204), gone.text
    shown = await meeting.shown()
    files = {"file": ("new.vtt", b"WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n<v Dana>New words</v>\n", "text/vtt")}
    with legacy_transcript_replacement(monkeypatch):
        await meeting.author("POST", "transcript/?mode=replace", files=files)
    assert (await _refreshed(meeting, shown))["replaced_history"] >= 1
