"""A connected chat whose messages become requests, over REST, on top of the ingest world.

``bot`` sends. Account :data:`STAFF` is ``author``'s once :func:`with_staff`
linked it; :data:`CLIENT` is nobody's. Editors also hold ``add_issues``.
A test that sends messages is ``serial``.
"""

from __future__ import annotations

from typing import Any

from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.request import Request
from specivo.models.role import Role
from specivo.services.permission_service import clear_role_cache
from tests.integration.chat_people_world import CLIENT, STAFF, link, start
from tests.integration.chat_world import chat
from tests.integration.ingest_world import build_ingest_world, conversation_of, message, sent
from tests.integration.meeting_world import World, call

MINE = "/api/v1/users/me/conversation-requests/"
#: Plain hours: every hour of every day is a working one.
ALWAYS = {"timezone": "UTC", "weekdays": [1, 2, 3, 4, 5, 6, 7], "start": "00:00", "end": "24:00", "holidays": []}


async def build_request_world(db: AsyncSession, prefix: str) -> World:
    """The project's hours are :data:`ALWAYS`; a test about working hours sets its own."""
    world = await build_ingest_world(db, prefix)
    role = await db.scalar(select(Role).where(Role.name == f"{prefix} Editor"))
    assert role is not None
    role.permissions = [*role.permissions, "add_issues"]
    world.project.settings = {**(world.project.settings or {}), "working_hours": ALWAYS}
    await db.commit()
    clear_role_cache(db)
    return world


async def with_staff(client: AsyncClient, db: AsyncSession, world: World, **fields: Any) -> dict:
    """A source with a connected chat, where :data:`STAFF` is ``author``."""
    source = await start(client, db, world, **fields)
    await link(client, world, source, STAFF, "author")
    return source


def says(account: str, external_id: str, minute: int, *, thread: str | None = None, **fields: Any) -> dict:
    if thread is not None:
        fields["thread"] = {"external_id": thread}
    sender = {"external_user_id": account, "display_name": "Dana Wong"}
    return message(external_id, minute=minute, sender=sender, **fields)


def client_says(external_id: str, minute: int, **fields: Any) -> dict:
    return says(CLIENT, external_id, minute, **fields)


def staff_says(external_id: str, minute: int, **fields: Any) -> dict:
    return says(STAFF, external_id, minute, **fields)


async def configure(client: AsyncClient, world: World, **settings: Any) -> dict:
    resp = await call(client, world, "manager", "PATCH", f"/api/v1/projects/{world.project.key}/", json=settings)
    assert resp.status_code == 200, resp.text
    return resp.json()


def listing(world: World, query: str = "") -> str:
    return f"/api/v1/projects/{world.project.key}/conversation-requests/{query}"


async def listed(client: AsyncClient, world: World, who: str = "author", query: str = "") -> list[dict]:
    resp = await call(client, world, who, "GET", listing(world, query))
    assert resp.status_code == 200, resp.text
    assert resp.json()["total_count"] == len(resp.json()["items"])
    return resp.json()["items"]


async def spans(client: AsyncClient, world: World, query: str = "") -> list[tuple[int, int, str]]:
    """First number, last number and status of each request, by the first number."""
    rows = await listed(client, world, "author", query)
    return sorted((r["first_number"], r["last_number"], r["status"]) for r in rows)


async def act(client: AsyncClient, world: World, who: str, request: dict, action: str = "", **body: Any) -> Response:
    """PATCH the request, or POST *action* on it."""
    method = "POST" if action else "PATCH"
    path = listing(world, f"{request['id']}/{f'{action}/' if action else ''}")
    if action in ("", "dismiss", "reopen", "link"):
        body.setdefault("lock_version", request["lock_version"])
    return await call(client, world, who, method, path, json=body)


async def as_now(client: AsyncClient, world: World, request: dict) -> dict:
    """The request after what happened to it since: with the version the next action needs."""
    return next(r for r in await listed(client, world) if r["id"] == request["id"])


async def in_chat(db: AsyncSession, world: World, source: dict, tail: str) -> str:
    row = await conversation_of(db, source)
    assert row is not None
    return chat(world, row.number, tail)


async def link_to(
    client: AsyncClient, db: AsyncSession, world: World, source: dict, number: int, target: str, **body: Any
) -> Response:
    url = await in_chat(db, world, source, f"passages/{number}/links/")
    return await call(client, world, "author", "POST", url, json={"target": target, **body})


async def request_row(db: AsyncSession, request_id: int) -> Request:
    return await db.get_one(Request, request_id, populate_existing=True)


async def one_request(client: AsyncClient, world: World, source: dict, *texts: str) -> dict:
    """The request of a client's messages *texts*."""
    await sent(client, world, source, *(client_says(f"q{i}", i, text=text) for i, text in enumerate(texts, start=1)))
    [request] = await listed(client, world)
    return request
