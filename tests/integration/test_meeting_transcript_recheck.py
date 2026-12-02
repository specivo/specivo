"""An import is checked again after its parse, under the meeting's lock, from fresh rows.

The parse runs with no database connection held and can take seconds. The
test holds it on an event (in its real worker thread) and changes the world
meanwhile, as a non-admin caller with Editor and delete rights who is not the
meeting's author: losing ``manage_meetings``, leaving the project, a revoked
API key, the meeting made restricted without them, the meeting deleted. Each
must refuse the import after the parse with nothing written and neither the
meeting's title nor the transcript in the body. A control changes nothing and
imports.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.auth import ApiKey
from specivo.models.meeting import Meeting
from specivo.models.member import Member, MemberRole
from specivo.models.passage import Passage
from specivo.models.role import Role
from specivo.services import transcripts
from tests.integration.meeting_world import World, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

TITLE = "Supplier negotiation"
TEXT = "The discount we accept is twelve percent"
VTT = f"WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n<v Alex Kim>{TEXT}.</v>\n".encode()
CALLER = "deleter"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MTK")


async def _member(db: AsyncSession, world: World) -> Member:
    found = await db.scalar(
        select(Member).where(Member.user_id == world.user(CALLER).id, Member.project_id == world.project.id)
    )
    assert found is not None
    return found


async def _lose_manage(db: AsyncSession, world: World, _number: int) -> None:
    member = await _member(db, world)
    viewer = await db.scalar(select(Role.id).where(Role.name == f"{world.prefix} Viewer"))
    await db.execute(delete(MemberRole).where(MemberRole.member_id == member.id))
    db.add(MemberRole(member_id=member.id, role_id=viewer))


async def _leave_project(db: AsyncSession, world: World, _number: int) -> None:
    member = await _member(db, world)
    await db.execute(delete(MemberRole).where(MemberRole.member_id == member.id))
    await db.execute(delete(Member).where(Member.id == member.id))


async def _revoke_key(db: AsyncSession, world: World, _number: int) -> None:
    await db.execute(update(ApiKey).where(ApiKey.user_id == world.user(CALLER).id).values(is_active=False))


async def _restrict(db: AsyncSession, world: World, number: int) -> None:
    await db.execute(
        update(Meeting)
        .where(Meeting.project_id == world.project.id, Meeting.number == number)
        .values(visibility="participants")
    )


async def _delete_meeting(db: AsyncSession, world: World, number: int) -> None:
    await db.execute(delete(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number))


async def _nothing(_db: AsyncSession, _world: World, _number: int) -> None:
    return None


Change = Callable[[AsyncSession, World, int], Awaitable[None]]


@pytest.mark.parametrize(
    ("change", "status"),
    [
        (_lose_manage, 403),
        (_leave_project, 404),
        (_revoke_key, 401),
        (_restrict, 404),
        (_delete_meeting, 404),
        (_nothing, 201),
    ],
    ids=["manage-removed", "left-project", "key-revoked", "made-restricted", "deleted", "control"],
)
async def test_an_import_is_checked_again_after_the_parse(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    change: Change,
    status: int,
) -> None:
    number = int((await create_meeting(client, world, title=TITLE))["number"])
    started, release = threading.Event(), threading.Event()
    real = transcripts.parse

    def held(*args: object) -> object:
        started.set()
        assert release.wait(10)
        return real(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(transcripts, "parse", held)
    task = asyncio.create_task(
        call(
            client,
            world,
            CALLER,
            "POST",
            f"{world.base}{number}/transcript/",
            files={"file": ("call.vtt", VTT)},
        )
    )
    for _ in range(500):
        if started.is_set():
            break
        await asyncio.sleep(0.01)
    assert started.is_set(), "the import never reached its parse"

    await change(db_session, world, number)
    await db_session.commit()
    release.set()
    resp = await task

    assert resp.status_code == status, resp.text
    stored = await db_session.scalar(
        select(func.count()).select_from(Passage).where(Passage.project_id == world.project.id)
    )
    if status == 201:
        assert stored == 1
        return
    assert stored == 0
    assert TITLE not in resp.text and TEXT not in resp.text
