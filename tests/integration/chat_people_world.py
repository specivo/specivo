"""Chat people over REST: writing as an account, linking one with a code, and reading who is who."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import ConversationMember
from specivo.conversations.models.passage import Speaker
from tests.integration.browser_session import browser_headers
from tests.integration.ingest_world import (
    CHAT_ID,
    SOURCES,
    chat_url,
    connect,
    conversation_of,
    create_source,
    message,
    prepare,
)
from tests.integration.meeting_world import World, call

ACCOUNTS = "/api/v1/users/me/chat-accounts/"
SECOND_CHAT = "-1002003005"
#: A client who uses a colleague's name and login.
STAFF, CLIENT = "700", "501"


async def start(client: AsyncClient, db: AsyncSession, world: World, **fields: Any) -> dict:
    """A source with one connected chat of ``author``, ready to take messages."""
    await prepare(db)
    source = await create_source(client, world, **fields)
    await connect(client, world, source)
    return source


async def write(
    client: AsyncClient,
    world: World,
    source: dict,
    account: str,
    external_id: str,
    *,
    name: str = "Dana Wong",
    username: str | None = None,
    chat_id: str = CHAT_ID,
    minute: int = 0,
    now: bool = False,
    **fields: Any,
) -> None:
    """A message of the account; *now*: sent this moment, as what counts after a link changed is."""
    if now:
        fields["occurred_at"] = datetime.now(UTC).isoformat()
    sender = {"external_user_id": account, "display_name": name, "username": username}
    event = message(external_id, minute=minute, sender=sender, **fields)
    resp = await call(
        client, world, "bot", "POST", chat_url(source, "events/", chat_id=chat_id), json={"events": [event]}
    )
    assert resp.status_code == 200 and resp.json()["results"][0]["result"] in ("stored", "updated"), resp.text


async def link_code(client: AsyncClient, world: World, who: str) -> str:
    headers = await browser_headers(client, world.user(who).login)
    resp = await client.post(ACCOUNTS, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["code"]


async def use_code(
    client: AsyncClient, world: World, source: dict, account: str, code: str, bot: str = "bot"
) -> Response:
    body = {"external_user_id": account, "link_code": code}
    return await call(client, world, bot, "POST", f"{SOURCES}{source['id']}/links/", json=body)


async def check_code(
    client: AsyncClient, world: World, source: dict, account: str, code: str, bot: str = "bot"
) -> Response:
    body = {"external_user_id": account, "link_code": code}
    return await call(client, world, bot, "POST", f"{SOURCES}{source['id']}/links/check/", json=body)


async def link(client: AsyncClient, world: World, source: dict, account: str, who: str) -> None:
    resp = await use_code(client, world, source, account, await link_code(client, world, who))
    assert resp.status_code == 200, resp.text


async def own_accounts(client: AsyncClient, world: World, who: str) -> list[dict]:
    resp = await call(client, world, who, "GET", ACCOUNTS)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def unlink(client: AsyncClient, world: World, who: str, account_id: int) -> int:
    headers = await browser_headers(client, world.user(who).login)
    return (await client.delete(f"{ACCOUNTS}{account_id}/", headers=headers)).status_code


async def people_url(db: AsyncSession, world: World, source: dict, chat_id: str = CHAT_ID) -> str:
    row = await conversation_of(db, source, chat_id)
    assert row is not None
    key = world.project.key if row.project_id == world.project.id else world.other.key
    return f"/api/v1/projects/{key}/conversations/chat/{row.number}/people/"


async def people(
    client: AsyncClient, db: AsyncSession, world: World, source: dict, who: str = "author", chat_id: str = CHAT_ID
) -> dict[str, dict]:
    """The chat's people as *who* sees them, by the account's id."""
    resp = await call(client, world, who, "GET", await people_url(db, world, source, chat_id))
    assert resp.status_code == 200, resp.text
    return {p["external_user_id"]: p for p in resp.json()["items"]}


async def map_to(
    client: AsyncClient,
    db: AsyncSession,
    world: World,
    source: dict,
    account: str,
    who: str = "author",
    chat_id: str = CHAT_ID,
    **target: Any,
) -> Response:
    speaker = await speaker_of(db, source, account, chat_id)
    url = await people_url(db, world, source, chat_id)
    return await call(client, world, who, "PATCH", f"{url}{speaker.id}/", json=target)


async def speakers_of(db: AsyncSession, source: dict, account: str, chat_id: str = CHAT_ID) -> list[Speaker]:
    """The account's speakers in the chat, the oldest first: more than one after an unlink."""
    row = await conversation_of(db, source, chat_id)
    assert row is not None
    rows = await db.scalars(
        select(Speaker)
        .where(Speaker.conversation_id == row.id, Speaker.external_user_id == account)
        .order_by(Speaker.id)
        .execution_options(populate_existing=True)
    )
    return list(rows)


async def speaker_of(db: AsyncSession, source: dict, account: str, chat_id: str = CHAT_ID) -> Speaker:
    """The account's one speaker in the chat."""
    [speaker] = await speakers_of(db, source, account, chat_id)
    return speaker


async def members(db: AsyncSession, source: dict, chat_id: str = CHAT_ID) -> dict[int, tuple[str, str]]:
    """Role and origin of each member of the chat, by user id."""
    row = await conversation_of(db, source, chat_id)
    assert row is not None
    rows = await db.scalars(
        select(ConversationMember)
        .where(ConversationMember.conversation_id == row.id)
        .execution_options(populate_existing=True)
    )
    return {m.user_id: (m.role, m.origin) for m in rows}


async def opens(
    client: AsyncClient, db: AsyncSession, world: World, source: dict, who: str, chat: str = CHAT_ID
) -> int:
    url = (await people_url(db, world, source, chat)).removesuffix("people/")
    return (await call(client, world, who, "GET", f"{url}passages/")).status_code
