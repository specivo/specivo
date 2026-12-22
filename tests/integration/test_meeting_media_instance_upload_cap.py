"""The instance-wide cap on concurrent recording uploads, over REST.

``MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL`` is taken in ``admit``, after
authentication, the meeting checks and the user's own cap, so a request
without valid credentials (or without ``manage_meetings``) never holds one of
the instance's slots. The slots are a sorted set in the test Valkey (each
xdist worker has its own database, flushed after every test).
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from pathlib import Path

import pytest
from httpx import AsyncClient, Response
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.exceptions import AppError
from specivo.core.redis import get_redis
from specivo.models.role import Role
from specivo.services import attachment_service, meeting_media_limits, meeting_media_service
from specivo.services.api_key_service import ApiKeyService
from specivo.services.meeting_media_limits import INSTANCE_UPLOADS, LeasePool, upload_slot
from specivo.services.permission_service import clear_role_cache
from tests.factories.user import ServiceAccountFactory
from tests.fixtures import meeting_media as samples
from tests.integration.meeting_world import World, build_world, call, create_meeting, join

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MIU")


@pytest.fixture
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    return target


@pytest.fixture
def caps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two uploads per user, twenty on the instance (the defaults); the disk bounds off."""
    settings = get_settings()
    for name, value in (
        ("meeting_media_project_quota_gb", 0),
        ("meeting_media_min_free_gb", 0),
        ("meeting_media_max_concurrent_uploads", 2),
        ("meeting_media_max_concurrent_uploads_total", 20),
    ):
        monkeypatch.setattr(settings, name, value)


def _files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


async def _meeting(client: AsyncClient, world: World) -> int:
    return int((await create_meeting(client, world))["number"])


async def _upload(client: AsyncClient, world: World, number: int, who: str | None = "author") -> Response:
    files = {"file": ("call.mp3", samples.mp3(), "audio/mpeg")}
    return await call(client, world, who, "POST", f"{world.base}{number}/media/", files=files)


async def _instance_leases() -> int:
    return int(await (await get_redis()).zcard(INSTANCE_UPLOADS.key))


async def _user_leases(user_id: int) -> int:
    return int(await (await get_redis()).zcard(f"meeting-media:uploads:{user_id}"))


def _busy(resp: Response) -> None:
    assert resp.status_code == 429, resp.text
    assert resp.json()["errors"][0]["code"] == "media_uploads_busy", resp.text
    assert resp.headers["retry-after"] == str(meeting_media_limits.BUSY_RETRY_AFTER_SECONDS)


async def _hold(stack: AsyncExitStack, user_ids: range) -> None:
    for user_id in user_ids:
        await stack.enter_async_context(upload_slot(user_id))


async def test_uploads_without_credentials_or_permission_take_no_slot(
    client: AsyncClient, world: World, upload_dir: Path, caps: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = await _meeting(client, world)
    asked: list[str] = []
    acquire = meeting_media_limits._acquire

    async def spy(pool: LeasePool, *args: object) -> bool | None:
        asked.append(pool.name)
        return await acquire(pool, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(meeting_media_limits, "_acquire", spy)
    monkeypatch.setattr(get_settings(), "meeting_media_max_concurrent_uploads_total", 1)
    async with upload_slot(5001):  # the instance is full
        asked.clear()
        assert (await _upload(client, world, number, who=None)).status_code == 401
        assert (await _upload(client, world, number, who="member")).status_code == 403
        assert asked == []
        assert await _instance_leases() == 1
        _busy(await _upload(client, world, number))
        assert asked == ["upload", "instance upload"]
    assert _files(upload_dir) == []


async def test_the_twenty_first_concurrent_upload_is_429(
    client: AsyncClient, world: World, upload_dir: Path, caps: None
) -> None:
    number = await _meeting(client, world)
    author = world.user("author").id
    async with AsyncExitStack() as stack:
        await _hold(stack, range(6001, 6021))  # twenty other users, one upload each
        assert await _instance_leases() == 20
        resp = await _upload(client, world, number)
        _busy(resp)
        assert "Too many recordings" in resp.json()["errors"][0]["message"]
        assert _files(upload_dir) == []
        # Refused by the instance: the user's own slot, taken first, is given back.
        assert await _user_leases(author) == 0
        assert await _instance_leases() == 20
    assert await _instance_leases() == 0
    assert (await _upload(client, world, number)).status_code == 201


async def test_the_users_own_cap_is_checked_first(
    client: AsyncClient, world: World, upload_dir: Path, caps: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "meeting_media_max_concurrent_uploads", 1)
    number = await _meeting(client, world)
    author = world.user("author").id
    async with upload_slot(author):
        assert await _instance_leases() == 1
        resp = await _upload(client, world, number)
        _busy(resp)
        assert "You are already uploading" in resp.json()["errors"][0]["message"]
        # A user at their own cap never takes one of the instance's slots.
        assert await _instance_leases() == 1
        assert (await _upload(client, world, number, who="manager")).status_code == 201
        assert await _instance_leases() == 1
    assert await _instance_leases() == 0


async def test_the_instance_slot_is_freed_after_success_refusal_and_error(
    client: AsyncClient, world: World, upload_dir: Path, caps: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = await _meeting(client, world)
    assert (await _upload(client, world, number)).status_code == 201
    assert await _instance_leases() == 0
    files = {"file": ("call.pdf", samples.pdf(), "application/pdf")}
    assert (await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)).status_code == 415
    assert await _instance_leases() == 0

    async def broken(*_args: object) -> None:
        raise RuntimeError("hook failed")

    monkeypatch.setattr(meeting_media_service, "media_stored", broken)
    with pytest.raises(RuntimeError, match="hook failed"):
        await _upload(client, world, number)
    assert await _instance_leases() == 0
    assert await _user_leases(world.user("author").id) == 0


async def test_an_instance_refusal_in_the_service_gives_the_users_slot_back(
    caps: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "meeting_media_max_concurrent_uploads_total", 1)
    async with upload_slot(7001):
        with pytest.raises(AppError) as refused:
            async with upload_slot(7002):
                pass
        assert refused.value.status_code == 429
        assert refused.value.code == "media_uploads_busy"
        assert await _user_leases(7002) == 0
    with pytest.raises(ValueError, match="boom"):
        async with upload_slot(7003):
            raise ValueError("boom")
    assert await _instance_leases() == 0
    assert await _user_leases(7001) == 0


async def test_a_cancelled_upload_gives_both_slots_back(caps: None) -> None:
    started = asyncio.Event()

    async def upload() -> None:
        async with upload_slot(7101):
            started.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(upload())
    await started.wait()
    assert await _instance_leases() == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await _instance_leases() == 0
    assert await _user_leases(7101) == 0


async def test_a_lease_taken_while_its_taker_is_cancelled_is_given_back(
    caps: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelled while Valkey is asked: the ask runs on, and the lease it takes is released at once."""
    asking = asyncio.Event()
    answer = asyncio.Event()
    acquire = meeting_media_limits._acquire

    async def slow(*args: object) -> bool | None:
        asking.set()
        await answer.wait()
        return await acquire(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(meeting_media_limits, "_acquire", slow)
    task = asyncio.create_task(meeting_media_limits.take(INSTANCE_UPLOADS, meeting_media_limits.INSTANCE))
    await asking.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    answer.set()
    await asyncio.gather(*meeting_media_limits._give_backs)
    assert await _instance_leases() == 0


async def _second_agent_for_author(db: AsyncSession, world: World) -> str:
    """Another service account working for ``author``, with Editor and a key; its name in ``world``."""
    agent = ServiceAccountFactory.build(
        login="miu_agent_author_two",
        display_name="MIU second agent for author",
        status="active",
        works_for_id=world.user("author").id,
    )
    db.add(agent)
    await db.flush()
    editor = await db.scalar(select(Role).where(Role.name == "MIU Editor"))
    assert editor is not None
    await join(db, agent, world.project, editor)
    _key, raw = await ApiKeyService().create_key(db, agent.id, "miu-agent-two", check_scope_access=False)
    await db.commit()
    clear_role_cache(db)
    world.users["agent_two"] = agent
    world.keys["agent_two"] = raw
    return "agent_two"


async def test_two_agents_of_one_person_share_that_persons_upload_slots(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    upload_dir: Path,
    caps: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An agent's upload counts against its person, so a person's agents cannot each take two slots."""
    second = await _second_agent_for_author(db_session, world)
    number = await _meeting(client, world)
    author = world.user("author").id
    acquire = meeting_media_limits._acquire
    keys: list[str] = []

    async def spy(pool: LeasePool, key: str, *args: object) -> bool | None:
        keys.append(key)
        return await acquire(pool, key, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(meeting_media_limits, "_acquire", spy)
    assert (await _upload(client, world, number, who="agent_for_author")).status_code == 201
    assert keys == [f"meeting-media:uploads:{author}", INSTANCE_UPLOADS.key]
    async with upload_slot(author), upload_slot(author):  # the person's two slots, held elsewhere
        _busy(await _upload(client, world, number, who="agent_for_author"))
        _busy(await _upload(client, world, number, who=second))
        assert await _user_leases(world.user("agent_for_author").id) == 0
        assert await _user_leases(world.users[second].id) == 0
        assert await _instance_leases() == 2
        # Another person is unaffected.
        assert (await _upload(client, world, number, who="manager")).status_code == 201
    assert await _user_leases(author) == 0


async def test_valkey_down_allows_the_upload(
    client: AsyncClient, world: World, upload_dir: Path, caps: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down() -> None:
        raise RedisConnectionError("Valkey is down")

    number = await _meeting(client, world)
    monkeypatch.setattr(get_settings(), "meeting_media_max_concurrent_uploads_total", 1)
    monkeypatch.setattr(meeting_media_limits, "get_redis", down)
    resp = await _upload(client, world, number)
    assert resp.status_code == 201, resp.text


async def test_zero_turns_the_instance_cap_off(
    client: AsyncClient, world: World, upload_dir: Path, caps: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "meeting_media_max_concurrent_uploads_total", 0)
    number = await _meeting(client, world)
    async with AsyncExitStack() as stack:
        await _hold(stack, range(8001, 8031))
        assert await _instance_leases() == 0
        assert (await _upload(client, world, number)).status_code == 201
