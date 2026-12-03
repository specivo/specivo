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

from specivo.conversations import transcripts
from specivo.conversations.models.passage import Passage
from specivo.models.auth import ApiKey
from specivo.models.meeting import Meeting
from specivo.models.member import Member, MemberRole
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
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


# ---------------------------------------------------------------------------
# Refusals are audited like the other meetings routes
# ---------------------------------------------------------------------------


def _without_route(details: dict | None) -> dict | None:
    if details is None:
        return None
    return {k: v for k, v in details.items() if k not in ("route", "method")}


async def _audit_rows(db: AsyncSession, user_id: int) -> list[tuple[object, ...]]:
    """The caller's audit rows, then deleted.

    Without what differs per request: id, request id, time, and the route and
    method of the request audit row (``api_request``), which name the route
    called; the last item of each tuple is that route.
    """
    rows = list(
        (
            await db.execute(
                select(SecurityAuditLog).where(SecurityAuditLog.user_id == user_id).order_by(SecurityAuditLog.id)
            )
        ).scalars()
    )
    await db.execute(delete(SecurityAuditLog).where(SecurityAuditLog.user_id == user_id))
    await db.commit()
    return [
        (
            r.event_type,
            r.user_id,
            r.resource_type,
            r.resource_id,
            r.project_id,
            r.permission,
            r.ip_address,
            r.user_agent,
            _without_route(r.details),
            r.request_id is not None,
            (r.details or {}).get("route"),
        )
        for r in rows
    ]


def _same_but_route(on_import: list[tuple[object, ...]], on_update: list[tuple[object, ...]]) -> None:
    """Field by field equal, except the route of the request row, which names each route."""
    assert [r[:-1] for r in on_import] == [r[:-1] for r in on_update]
    assert [r[-1] for r in on_import if r[0] == "api_request"] == [
        "/api/v1/projects/{project_key}/meetings/{number}/transcript/"
    ]
    assert [r[-1] for r in on_update if r[0] == "api_request"] == ["/api/v1/projects/{project_key}/meetings/{number}/"]


def _denials(rows: list[tuple[object, ...]]) -> list[tuple[object, ...]]:
    return [r for r in rows if r[0] == "access_denied"]


async def _patch(client: AsyncClient, world: World, who: str, number: int) -> int:
    meeting = await call(client, world, "author", "GET", f"{world.base}{number}/")
    resp = await call(
        client,
        world,
        who,
        "PATCH",
        f"{world.base}{number}/",
        json={"lock_version": meeting.json()["lock_version"], "location": "Room 4"},
    )
    return resp.status_code


async def _import(client: AsyncClient, world: World, who: str, number: int) -> int:
    resp = await call(client, world, who, "POST", f"{world.base}{number}/transcript/", files={"file": ("a.vtt", VTT)})
    assert TITLE not in resp.text and TEXT not in resp.text
    return resp.status_code


@pytest.mark.parametrize(
    ("who", "status", "audited"),
    [
        ("issues_only", 404, True),  # in the project without view_meetings: audited refusal of view_meetings
        ("outsider", 404, False),  # not in the project: 404 without a row, on every route
        ("member", 403, True),  # may open the meeting, lacks manage_meetings
    ],
)
async def test_a_refused_import_is_audited_like_a_refused_update(
    client: AsyncClient, world: World, db_session: AsyncSession, who: str, status: int, audited: bool
) -> None:
    number = int((await create_meeting(client, world, title=TITLE))["number"])
    user_id = world.user(who).id
    await _audit_rows(db_session, user_id)

    assert await _patch(client, world, who, number) == status
    on_update = await _audit_rows(db_session, user_id)
    assert await _import(client, world, who, number) == status
    on_import = await _audit_rows(db_session, user_id)

    _same_but_route(on_import, on_update)
    assert bool(_denials(on_import)) is audited
    if audited:
        [row] = _denials(on_import)
        assert row[1] == user_id and row[4] == world.project.id
        assert row[6] == "127.0.0.1" and row[7] and row[9] is True  # address, user agent, request id


async def _import_while(
    client: AsyncClient,
    world: World,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    number: int,
    change: Change,
) -> int:
    started, release = threading.Event(), threading.Event()
    real = transcripts.parse

    def held(*args: object) -> object:
        started.set()
        assert release.wait(10)
        return real(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(transcripts, "parse", held)
    task = asyncio.create_task(_import(client, world, CALLER, number))
    for _ in range(500):
        if started.is_set():
            break
        await asyncio.sleep(0.01)
    assert started.is_set()
    await change(db, world, number)
    await db.commit()
    release.set()
    status = await task
    monkeypatch.setattr(transcripts, "parse", real)
    return status


@pytest.mark.parametrize(("change", "status"), [(_lose_manage, 403), (_restrict, 404)], ids=["manage", "restricted"])
async def test_a_refusal_after_the_parse_is_audited_like_a_refused_update(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    change: Change,
    status: int,
) -> None:
    number = int((await create_meeting(client, world, title=TITLE))["number"])
    user_id = world.user(CALLER).id
    await _audit_rows(db_session, user_id)

    assert await _import_while(client, world, db_session, monkeypatch, number, change) == status
    on_import = await _audit_rows(db_session, user_id)
    assert await _patch(client, world, CALLER, number) == status
    on_update = await _audit_rows(db_session, user_id)

    _same_but_route(on_import, on_update)
    # Losing manage_meetings is an audited permission refusal; a meeting that became
    # restricted is a 404 without a row, as on every route.
    assert len(_denials(on_import)) == (1 if change is _lose_manage else 0)
    assert (
        await db_session.scalar(select(func.count()).select_from(Passage).where(Passage.project_id == world.project.id))
        == 0
    )


# ---------------------------------------------------------------------------
# The account rule of the way the caller signed in
# ---------------------------------------------------------------------------

STATUSES = ("locked", "pending_verification", "deactivated")


async def _session_headers(client: AsyncClient, world: World) -> dict[str, str]:
    from tests.factories.user import TEST_PASSWORD

    resp = await client.post("/api/v1/auth/login/", json={"login": world.user(CALLER).login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _held_import(
    client: AsyncClient,
    world: World,
    db: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    number: int,
    headers: dict[str, str],
    status: str | None,
) -> int:
    """Import as *headers* while the parse is held; the caller's account gets *status* meanwhile."""
    started, release = threading.Event(), threading.Event()
    real = transcripts.parse

    def held(*args: object) -> object:
        started.set()
        assert release.wait(10)
        return real(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(transcripts, "parse", held)
    task = asyncio.create_task(
        client.post(f"{world.base}{number}/transcript/", headers=headers, files={"file": ("a.vtt", VTT)})
    )
    for _ in range(500):
        if started.is_set():
            break
        await asyncio.sleep(0.01)
    assert started.is_set()
    if status is not None:
        await db.execute(update(User).where(User.id == world.user(CALLER).id).values(status=status))
        await db.commit()
    release.set()
    resp = await task
    monkeypatch.setattr(transcripts, "parse", real)
    assert TITLE not in resp.text and TEXT not in resp.text
    return resp.status_code


async def _passages(db: AsyncSession, world: World) -> int:
    return int(
        await db.scalar(select(func.count()).select_from(Passage).where(Passage.project_id == world.project.id)) or 0
    )


@pytest.mark.parametrize("status", [*STATUSES, None], ids=[*STATUSES, "control"])
async def test_a_session_caller_must_stay_active(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, status: str | None
) -> None:
    number = int((await create_meeting(client, world, title=TITLE))["number"])
    headers = await _session_headers(client, world)

    code = await _held_import(client, world, db_session, monkeypatch, number, headers, status)

    if status is None:
        assert code == 201 and await _passages(db_session, world) == 1
    else:
        assert code == 401 and await _passages(db_session, world) == 0


@pytest.mark.parametrize("status", [*STATUSES, None], ids=[*STATUSES, "control"])
async def test_an_api_key_caller_follows_the_api_key_rule(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, status: str | None
) -> None:
    number = int((await create_meeting(client, world, title=TITLE))["number"])
    headers = {"Authorization": f"Bearer {world.keys[CALLER]}"}

    code = await _held_import(client, world, db_session, monkeypatch, number, headers, status)

    # The same key with the same account state on another meetings route.
    lock_version = (await call(client, world, "author", "GET", f"{world.base}{number}/")).json()["lock_version"]
    plain = await client.patch(
        f"{world.base}{number}/", headers=headers, json={"lock_version": lock_version, "location": "Room 4"}
    )
    if status == "deactivated":
        assert (code, plain.status_code) == (401, 401)
        assert await _passages(db_session, world) == 0
    else:
        # A locked or unverified account keeps its keys, here as on every route.
        assert (code, plain.status_code) == (201, 200)
        assert await _passages(db_session, world) == 1
