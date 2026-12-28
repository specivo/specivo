"""Things said in a meeting and written in chats, to search: on top of the chat ingest world.

Times are relative to today, so what is recent stays inside the default
window of a search. A test that stores a message is ``serial`` (see
``ingest_world.prepare``).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import Passage
from specivo.conversations.models.search import PassageChunk, PassageEmbedding
from tests.integration.browser_session import browser_headers
from tests.integration.ingest_world import CHAT_ID, connect, conversation_of, create_source, message, prepare, sent
from tests.integration.meeting_world import World, call, create_meeting

SEARCH = "/api/v1/search/"
#: Noon two days ago: the messages of a test never cross a month, and are always in the past.
NOW = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=2)


def said(external_id: str, text: str, *, at: datetime | None = None, minute: float = 0, **fields: Any) -> dict:
    """A message sent *minute* minutes after :data:`NOW` (or *at*)."""
    moment = (at or NOW) + timedelta(minutes=minute)
    return message(external_id, text, occurred_at=moment.isoformat(), **fields)


async def open_chat(
    client: AsyncClient, db: AsyncSession, world: World, chat_id: str = CHAT_ID, source: dict | None = None, **code: Any
) -> dict:
    """A connected chat of ``author`` whose people open it alone, unless *code* says ``access="project"``."""
    await prepare(db)
    source = source or await create_source(client, world)
    await connect(client, world, source, chat_id=chat_id, **code)
    return source


async def write(client: AsyncClient, world: World, source: dict, *events: dict) -> None:
    rows = await sent(client, world, source, *events)
    assert {row["result"] for row in rows} <= {"stored", "updated"}, rows


async def meeting_with(client: AsyncClient, world: World, *cues: tuple[str, str], who: str = "author", **fields) -> int:
    """A meeting of the day before yesterday that said *cues* (speaker, text); its number."""
    starts = NOW.replace(tzinfo=None).isoformat()
    made = await create_meeting(client, world, who, **{"starts_at": starts, "timezone": "UTC", **fields})
    number = int(made["number"])
    body = "WEBVTT\n\n" + "".join(
        f"00:00:{i * 4:02d}.000 --> 00:00:{i * 4 + 4:02d}.000\n<v {speaker}>{text}</v>\n\n"
        for i, (speaker, text) in enumerate(cues)
    )
    files = {"file": ("call.vtt", body.encode(), "text/vtt")}
    resp = await call(client, world, who, "POST", f"{world.base}{number}/transcript/", files=files)
    assert resp.status_code == 201, resp.text
    return number


async def redact(client: AsyncClient, world: World, url: str, row: Passage, word: str) -> None:
    """Hide *word* in the passage, as only a person signed in in a browser may."""
    start = row.text.index(word)
    body = {"start": start, "end": start + len(word), "lock_version": row.lock_version}
    headers = await browser_headers(client, world.user("author").login)
    resp = await client.post(url, json=body, headers=headers)
    assert resp.status_code == 200, resp.text


async def ask(client: AsyncClient, world: World, who: str, q: str, /, **params: Any) -> Response:
    return await call(client, world, who, "GET", SEARCH, params={"q": q, **params})


async def found(client: AsyncClient, world: World, who: str, q: str, /, **params: Any) -> dict:
    resp = await ask(client, world, who, q, **params)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def refs(client: AsyncClient, world: World, who: str, q: str, /, **params: Any) -> set[str]:
    """The passages found, by ref; the total counts exactly them."""
    body = await found(client, world, who, q, **params)
    got = [item["ref"] for item in body["items"] if item["result_type"] == "passage"]
    others = [item for item in body["items"] if item["result_type"] != "passage"]
    assert body["total_count"] == len(got) + len(others), body
    assert len(set(got)) == len(got)
    return set(got)


async def chunks(db: AsyncSession, conversation: Conversation) -> list[PassageChunk]:
    rows = await db.scalars(
        select(PassageChunk)
        .where(PassageChunk.kind == conversation.kind, PassageChunk.conversation_id == conversation.id)
        .order_by(PassageChunk.occurred_from, PassageChunk.first_number)
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def texts(db: AsyncSession, source: dict, chat_id: str = CHAT_ID) -> list[str]:
    """What the chunks of the source's chat say."""
    row = await conversation_of(db, source, chat_id)
    assert row is not None
    return [chunk.content for chunk in await chunks(db, row)]


async def meeting_row(db: AsyncSession, world: World, number: int) -> Conversation:
    row = await db.scalar(
        select(Conversation).where(
            Conversation.project_id == world.project.id, Conversation.kind == "meeting", Conversation.number == number
        )
    )
    assert row is not None
    return row


async def embed_all(db: AsyncSession, rows: Sequence[PassageChunk], model_id: int, dimensions: int = 384) -> None:
    """A vector for each chunk, whatever the model would say."""
    db.add_all(
        PassageEmbedding(
            kind=c.kind, chunk_id=c.id, model_id=model_id, project_id=c.project_id, embedding=[0.1] * dimensions
        )
        for c in rows
    )
    await db.flush()


async def vectors_of(db: AsyncSession, ids: Sequence[uuid.UUID]) -> int:
    stmt = select(func.count()).select_from(PassageEmbedding).where(PassageEmbedding.chunk_id.in_(ids))
    return int(await db.scalar(stmt) or 0)
