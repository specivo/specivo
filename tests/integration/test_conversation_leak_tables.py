"""Where hidden and deleted words are kept, read from the tables: a view that hides them proves nothing.

Every table of the application is searched, the conversations' and core's (``erasure_world.tables_holding``), in one
chat that goes through all three: words hidden by a redaction are in the two tables made for them and nowhere else;
once the message is deleted, which purges them (a chat has no other purge), they are in none; after the erasure of a
person nothing says who they were or what they wrote. The embedding task never runs here: the vectors go with the
words, in the same transaction. The retention run is in ``test_conversations_journeys.py``. Not looked at: Valkey, old
row versions, the WAL and backups.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.search import PassageChunk
from specivo.models.search import EmbeddingModel
from specivo.testing.no_ai import AiGuard
from tests.integration.chat_leak_world import MARKERS, REDACTED, ChatLeakWorld, build_chat_leak_world
from tests.integration.conversation_search_world import embed_all, vectors_of
from tests.integration.erasure_world import account, admin_headers, erase, tables_holding

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

#: Made to keep what a redaction hid, for administrators.
KEEPERS = {"conv.passage_redactions", "conv.passage_revision_originals"}
#: What the erased person wrote or is known by; the rest belongs to the chat or to staff.
THEIRS = ("message", "revision", "transcript", "filename", "speaker", "username", "account", "participant")


@pytest.fixture
async def chats(
    client: AsyncClient, db_session: AsyncSession, no_ai_instance: AiGuard, steady_readings: None
) -> ChatLeakWorld:
    return await build_chat_leak_world(client, db_session)


async def _embedded(db: AsyncSession, chat_id: int) -> list[PassageChunk]:
    """The chunks of the chat, each with a vector."""
    model = EmbeddingModel(name="tables-test", provider="mock", model_name="tables-test", dimensions=384)
    db.add(model)
    await db.flush()
    rows = list(await db.scalars(select(PassageChunk).where(PassageChunk.conversation_id == chat_id)))
    await embed_all(db, rows, model.id)
    await db.commit()
    return rows


async def _delete(client: AsyncClient, chats: ChatLeakWorld, number: int) -> None:
    """A signed-in administrator deletes the message, as it takes for one with hidden words."""
    url = f"/api/v1/projects/{chats.key}/conversations/chat/1/passages/{number}/"
    resp = await client.delete(url, headers=await admin_headers(client, chats.world))
    assert resp.status_code == 200, resp.text


async def test_hidden_and_deleted_words_are_in_no_other_table(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld
) -> None:
    held = set(await tables_holding(db_session, REDACTED))
    assert held and held <= KEEPERS
    for name in ("message", "transcript"):
        assert {"conv.passage_chunks"} <= set(await tables_holding(db_session, MARKERS[name])), name

    rows = await _embedded(db_session, chats.chat_ids[0])
    of_message = [c.id for c in rows if MARKERS["message"] in c.content]
    of_hidden = [c.id for c in rows if "[redacted]" in c.content]
    assert await vectors_of(db_session, of_message) and await vectors_of(db_session, of_hidden)
    for number, gone in ((3, (REDACTED,)), (2, (MARKERS["revision"],)), (1, ())):
        await _delete(client, chats, number)
        for words in gone:
            assert await tables_holding(db_session, words) == [], number
    for name in ("message", "transcript", "filename"):
        assert await tables_holding(db_session, MARKERS[name]) == [], name
    assert await vectors_of(db_session, [*of_message, *of_hidden]) == 0


async def test_nothing_of_an_erased_person_is_in_any_table(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld
) -> None:
    for name in THEIRS:
        assert await tables_holding(db_session, MARKERS[name]), f"{name}: nothing to erase, so nothing is proved"
    rows = await _embedded(db_session, chats.chat_ids[0])
    # The participant too: a speaker matched to somebody who was not picked stays, which the preview says.
    who = {
        "accounts": [account(chats.source, MARKERS["account"])],
        "external_participant_ids": [chats.ids["participant"]],
    }
    done = await erase(client, db_session, chats.world, **who)
    assert (done["status"], done["error"]) == ("done", None)
    left = {name: await tables_holding(db_session, words) for name, words in _words().items()}
    assert not {name: tables for name, tables in left.items() if tables}
    assert await vectors_of(db_session, [c.id for c in rows if MARKERS["message"] in c.content]) == 0


def _words() -> dict[str, str]:
    return {**{name: MARKERS[name] for name in THEIRS}, "redacted": REDACTED}
