"""The chats world with people who manage clients.

``Editor`` also holds ``manage_clients``, so ``author`` manages the clients of
the project, ``other_member`` those of the other one, and ``manager`` (``*``
here, Editor there) both. ``member``, ``participant`` and ``issues_only`` see
clients and change none. Of the agents, ``agent`` works for ``member``,
``agent_for_author`` for ``author`` and ``autonomous`` for nobody, all three
with Editor.
"""

from __future__ import annotations

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.role import Role
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import ServiceAccountFactory
from tests.integration.chat_world import build_chat_world
from tests.integration.meeting_world import World, call, join

CLIENTS = "/api/v1/clients/"
NOTES = "Pays late, call Dana first."


async def build_client_world(db: AsyncSession, prefix: str) -> World:
    world = await build_chat_world(db, prefix)
    editor = await db.scalar(select(Role).where(Role.name == f"{prefix} Editor"))
    assert editor is not None
    editor.permissions = [*editor.permissions, "manage_clients"]
    await join(db, world.user("manager"), world.other, editor)
    login = f"{prefix.lower()}_autonomous"
    robot = ServiceAccountFactory.build(login=login, display_name=login, status="active", works_for_id=None)
    db.add(robot)
    await db.flush()
    await join(db, robot, world.project, editor)
    _key, raw = await ApiKeyService().create_key(db, robot.id, login)
    world.users["autonomous"], world.keys["autonomous"] = robot, raw
    await db.commit()
    clear_role_cache(db)
    return world


def of(world: World, *, dedicated: bool = False) -> list[dict]:
    """The project of the world, as a client's only one."""
    return [{"key": world.project.key, "dedicated": dedicated}]


def both(world: World) -> list[dict]:
    return [{"key": world.project.key}, {"key": world.other.key}]


async def make_client(client: AsyncClient, world: World, name: str, who: str = "author", **fields: object) -> dict:
    body = {"name": name, "projects": of(world), **fields}
    resp = await call(client, world, who, "POST", CLIENTS, json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def change(client: AsyncClient, world: World, who: str, made: dict, **fields: object) -> dict:
    """PATCH the client *made* at its present version; the answer."""
    now = (await call(client, world, who, "GET", f"{CLIENTS}{made['key']}/")).json()
    body = {"lock_version": now["lock_version"], **fields}
    resp = await call(client, world, who, "PATCH", f"{CLIENTS}{made['key']}/", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def names(client: AsyncClient, world: World, who: str, path: str, **params: object) -> list[str]:
    """The names in a list of clients; its count says the same."""
    resp = await call(client, world, who, "GET", path, params=params)
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert resp.json()["total_count"] == len(items)
    return [item["name"] for item in items]


def clients_of(key: str) -> str:
    return f"/api/v1/projects/{key}/clients/"
