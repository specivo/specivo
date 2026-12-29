"""Export files as Telegram Desktop writes them, brought into a chat over REST, and the job in the test's session.

The chat of :func:`connected` is a supergroup, so its id has the form a bot
sees: ``-100`` and the number in the file.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.history_import import HistoryImport, HistoryImportFile
from specivo.conversations.models.passage import Passage
from specivo.services import chat_history_import
from tests.integration.chat_world import chat
from tests.integration.ingest_world import START, chat_url, connect, conversation_of, create_source
from tests.integration.meeting_world import World, call

FILE_ID = 2003004005
SUPERGROUP = f"-100{FILE_ID}"


def said(number: int, text: Any = None, *, at: datetime | None = None, by: int = 501, **fields: Any) -> dict[str, Any]:
    """Message *number*, sent as many minutes after ``START``; by the client Dana Wong."""
    sent_at = at or START + timedelta(minutes=number)
    names = {501: "Dana Wong", 777: "Sam Lee"}
    return {
        "id": number,
        "type": "message",
        "date": "2026-12-03T10:00:00",
        "date_unixtime": str(int(sent_at.timestamp())),
        "from": names.get(by, f"Person {by}"),
        "from_id": f"user{by}",
        "text": f"Message {number}" if text is None else text,
        **fields,
    }


def joined(number: int) -> dict[str, Any]:
    return {
        "id": number,
        "type": "service",
        "date_unixtime": str(int(START.timestamp())),
        "actor": "Dana Wong",
        "actor_id": "user501",
        "action": "join_group_by_link",
        "text": "",
    }


def export(*messages: Any, **head: Any) -> bytes:
    body = {"name": "Harbour group", "type": "private_supergroup", "id": FILE_ID, "messages": list(messages)}
    return json.dumps({**body, **head}, ensure_ascii=False, indent=1).encode()


async def connected(client: AsyncClient, world: World, **source: Any) -> dict:
    """A source with a supergroup everybody in the project may read; ``number`` is the chat's."""
    made = await create_source(client, world, **source)
    ref = (await connect(client, world, made, chat_id=SUPERGROUP, access="project"))["ref"]
    return {**made, "number": int(ref.rpartition("/")[2])}


async def bring(
    client: AsyncClient, world: World, source: dict, content: bytes, who: str = "author", tail: str = "", **headers: str
) -> Response:
    url = chat(world, source["number"], f"history/{tail}")
    auth = {"Authorization": f"Bearer {world.keys[who]}", "Content-Type": "application/json"}
    return await client.post(url, content=content, headers={**auth, **headers})


async def imported(client: AsyncClient, world: World, source: dict, *messages: Any, who: str = "author") -> dict:
    """What a small file did, stored at once."""
    resp = await bring(client, world, source, export(*messages), who)
    assert resp.status_code == 200, resp.text
    assert resp.json()["state"] == "done"
    return resp.json()


async def bot_sends(client: AsyncClient, world: World, source: dict, *events: Any, **body: Any) -> list[dict]:
    url = chat_url(source, "events/", SUPERGROUP)
    resp = await call(client, world, "bot", "POST", url, json={"events": list(events), **body})
    assert resp.status_code == 200, resp.text
    return resp.json()["results"]


async def tell(db: AsyncSession, source: dict, at: datetime) -> None:
    """As if the bot had posted the notice *at* that time."""
    values = {"notice_language": "en", "notice_version": 1, "notice_external_id": "n", "notice_posted_at": at}
    chat_id = (await chat_of(db, source)).id
    await db.execute(update(Conversation).where(Conversation.id == chat_id).values(first_notice_at=at, **values))
    await db.commit()


async def queued(client: AsyncClient, world: World, source: dict, *messages: Any, who: str = "author") -> int:
    """The import of a file that waits for the job (the test lowered ``DIRECT_MESSAGES``)."""
    resp = await bring(client, world, source, export(*messages), who)
    assert resp.status_code == 202, resp.text
    assert (resp.json()["state"], resp.json()["position"]) == ("queued", 0)
    return int(resp.json()["id"])


async def run_batches(db: AsyncSession, batches: int) -> int:
    """The job, stopped after so many batches."""
    left = iter([False] * (batches + 1))
    return await chat_history_import.run(db, lambda: next(left, True))


async def row_of(db: AsyncSession, import_id: int) -> HistoryImport:
    return await db.get_one(HistoryImport, import_id, populate_existing=True)


async def files(db: AsyncSession) -> int:
    return int(await db.scalar(select(func.count()).select_from(HistoryImportFile)) or 0)


async def chat_of(db: AsyncSession, source: dict) -> Conversation:
    row = await conversation_of(db, source, SUPERGROUP)
    assert row is not None
    return row


async def passages(db: AsyncSession, source: dict) -> list[Passage]:
    """What is stored of the chat, by time."""
    found = await db.scalars(
        select(Passage)
        .where(Passage.conversation_id == (await chat_of(db, source)).id)
        .order_by(Passage.occurred_at, Passage.number)
        .execution_options(populate_existing=True)
    )
    return list(found)


async def texts(db: AsyncSession, source: dict) -> list[str]:
    return [passage.text for passage in await passages(db, source)]


async def shown(client: AsyncClient, world: World, source: dict, who: str = "author") -> dict | None:
    """The chat's last import as *who* sees it with the chat."""
    resp = await call(client, world, who, "GET", chat(world, source["number"]))
    assert resp.status_code == 200, resp.text
    return resp.json()["history_import"]
