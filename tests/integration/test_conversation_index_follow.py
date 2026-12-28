"""Whatever changes in a conversation, following it leaves the index that cutting everything again would make.

Random changes to the stored passages, without the API: long turns that fill
several chunks, messages without words, late ones, deleted and removed ones,
and messages that change their speaker or thread.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.ids import uuid7_at
from specivo.conversations.models.conversation import KIND_MEETING, Conversation, Thread
from specivo.conversations.models.message import PassageAttachment
from specivo.conversations.models.passage import STATE_DELETED, STATE_LIVE, Passage, Speaker
from specivo.conversations.services import chunking, index
from specivo.testing.no_ai import AiGuard
from tests.integration.conversation_search_world import NOW, chunks, meeting_row, meeting_with, open_chat, said, write
from tests.integration.ingest_world import build_ingest_world, conversation_of
from tests.integration.meeting_world import World, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_ingest_world(db_session, "CSF")


@pytest.fixture
async def chat(client: AsyncClient, world: World, db_session: AsyncSession) -> Conversation:
    source = await open_chat(client, db_session, world)
    await write(client, world, source, said("0", "Long before", at=NOW - timedelta(hours=9)))
    row = await conversation_of(db_session, source)
    assert row is not None
    return row


@pytest.fixture
async def meeting(client: AsyncClient, world: World, db_session: AsyncSession) -> Conversation:
    return await meeting_row(db_session, world, await meeting_with(client, world, ("Alex", "Hello.")))


class _Script:
    """A conversation whose stored passages a test changes by hand, telling the index what it touched."""

    def __init__(self, db: AsyncSession, row: Conversation, speakers: Sequence[int], threads: Sequence[int | None]):
        self.db, self.row, self.speakers, self.threads = db, row, speakers, threads
        self.rows: list[Passage] = []
        self.number = 100

    @classmethod
    async def of(cls, db: AsyncSession, row: Conversation) -> _Script:
        speakers = [Speaker(conversation_id=row.id, label=name, label_normalized=name) for name in ("one", "two")]
        threads = [] if row.kind == KIND_MEETING else [Thread(conversation_id=row.id, external_thread_id="t")]
        db.add_all([*speakers, *threads])
        await db.flush()
        return cls(db, row, [s.id for s in speakers], [None, *(t.id for t in threads)])

    def passage(self, at: datetime, text: str, **fields: Any) -> Passage:
        self.number += 1
        place = int((at - NOW).total_seconds()) * 1000 + self.number if self.row.kind == KIND_MEETING else None
        made = Passage(
            kind=self.row.kind,
            id=uuid7_at(at),
            conversation_id=self.row.id,
            project_id=self.row.project_id,
            number=self.number,
            occurred_at=at,
            position=place,
            text=text,
            text_origin="typed",
            **{"speaker_id": self.speakers[0], "state": STATE_LIVE, **fields},
        )
        self.db.add(made)
        self.rows.append(made)
        return made

    async def follow(self, touched: Sequence[Passage]) -> None:
        await self.db.flush()
        await index.follow(self.db, self.row, {one.id for one in touched})

    async def check(self, what: object = None) -> None:
        """A rebuild finds nothing to change."""
        before = {c.id: (tuple(c.passage_ids), c.content) for c in await chunks(self.db, self.row)}
        await index.rebuild(self.db, self.row)
        after = {c.id: (tuple(c.passage_ids), c.content) for c in await chunks(self.db, self.row)}
        assert after == before, what


async def _changed(script: _Script, rng: random.Random) -> tuple[str, list[Passage]]:
    """One random change; what it was, and the passages it touched."""
    row = rng.choice(script.rows)
    what = rng.choice(["add", "add", "add", "edit", "empty", "speaker", "delete", "thread", "file", "burst"])
    if what == "add" or what == "burst":
        burst = range(rng.randint(3, 8) if what == "burst" else 1)
        start = rng.randint(0, 7200)
        size = rng.choice([20, 300, 600, 1600])
        return what, [
            script.passage(
                NOW + timedelta(seconds=start + 30 * n),
                "w" * size,
                speaker_id=rng.choice(script.speakers),
                thread_id=rng.choice(script.threads),
            )
            for n in burst
        ]
    if what == "edit":
        row.text = "e" * rng.choice([1, 200, 700, 3100])
    elif what == "empty":
        row.text = ""
    elif what == "speaker":
        row.speaker_id = rng.choice(script.speakers)
    elif what == "thread":
        row.thread_id = rng.choice(script.threads)
    elif what == "delete":
        row.state = STATE_DELETED
    elif script.row.kind != KIND_MEETING:
        used = await script.db.scalar(select(func.count()).where(PassageAttachment.passage_id == row.id))
        script.db.add(
            PassageAttachment(
                kind=row.kind,
                passage_id=row.id,
                position=int(used or 0),
                conversation_id=row.conversation_id,
                attachment_kind="voice",
                text="f" * 100,
            )
        )
    return what, [row]


@pytest.mark.parametrize("kind", ["chat", "meeting"])
@pytest.mark.parametrize("seed", range(5))
async def test_following_random_changes_is_what_a_rebuild_makes(
    db_session: AsyncSession,
    chat: Conversation,
    meeting: Conversation,
    kind: str,
    seed: int,
) -> None:
    rng = random.Random(seed)
    script = await _Script.of(db_session, chat if kind == "chat" else meeting)
    first = [script.passage(NOW + timedelta(seconds=240 * n), "a" * 400) for n in range(30)]
    await script.follow(first)
    await script.check("the start")
    done = []
    for _step in range(25):
        what, touched = await _changed(script, rng)
        done.append(what)
        await script.follow(touched)
        await script.check(done)


async def test_a_shorter_message_moves_every_cut_after_it(db_session: AsyncSession, chat: Conversation) -> None:
    script = await _Script.of(db_session, chat)
    rows = [script.passage(NOW + timedelta(minutes=n), str(n) * 400) for n in range(8)]
    await script.follow(rows)
    assert [len(chunk.passage_ids) for chunk in (await chunks(db_session, chat))[1:]] == [3, 3, 2]
    rows[1].text = "short"
    await script.follow([rows[1]])
    assert [len(chunk.passage_ids) for chunk in (await chunks(db_session, chat))[1:]] == [4, 3, 1]
    await script.check()


async def test_the_first_message_of_a_long_turn_moves_its_hour(db_session: AsyncSession, chat: Conversation) -> None:
    script = await _Script.of(db_session, chat)
    rows = [script.passage(NOW + timedelta(minutes=4 * n), "Yes") for n in range(30)]
    await script.follow(rows)
    rows[0].state = STATE_DELETED
    await script.follow([rows[0]])
    turn, _rest = (await chunks(db_session, chat))[1:]
    assert turn.passage_ids[0] == rows[1].id
    assert turn.occurred_to - turn.occurred_from == chunking.TURN_MAX
    await script.check()


async def test_a_photo_without_words_ends_no_turn(db_session: AsyncSession, chat: Conversation) -> None:
    script = await _Script.of(db_session, chat)
    for n, words in enumerate(("One", "", "Three")):
        await script.follow([script.passage(NOW + timedelta(minutes=n), words)])
    assert [chunk.content for chunk in await chunks(db_session, chat)][1:] == ["One\nThree"]


async def test_a_message_that_leaves_its_thread_joins_those_around_it(
    db_session: AsyncSession, chat: Conversation
) -> None:
    script = await _Script.of(db_session, chat)
    one, other = script.speakers
    rows = [
        script.passage(NOW + timedelta(minutes=n), words, speaker_id=who)
        for n, (words, who) in enumerate((("One", one), ("Aside", other), ("Three", one)))
    ]
    await script.follow(rows)
    assert [chunk.content for chunk in await chunks(db_session, chat)][1:] == ["One", "Aside", "Three"]
    rows[1].thread_id = script.threads[1]
    await script.follow([rows[1]])
    assert [chunk.content for chunk in await chunks(db_session, chat)][1:] == ["One\nThree", "Aside"]
    await script.check()
