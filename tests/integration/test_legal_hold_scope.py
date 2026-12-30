"""What a legal hold reaches beyond the text: the whole project, and the recording of a meeting."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from specivo.conversations import api as conversations
from specivo.core.exceptions import AppError
from specivo.core.utils import utcnow
from specivo.models.attachment import Attachment
from specivo.models.meeting import Meeting
from specivo.models.project import EnabledModule, Project, ProjectKeyRefreshRequest
from specivo.models.speech_job import KIND_CONVERT, RESULT_STORED, SpeechJob
from specivo.models.user import User
from specivo.services import attachment_service, project_purge
from specivo.services.meeting_media_probe import apply_result
from specivo.services.meeting_media_service import MeetingMediaService
from specivo.services.speech import playback_copy
from specivo.testing.factories.meeting import add_meeting
from specivo.testing.factories.project import ProjectFactory
from specivo.testing.factories.user import AdminUserFactory
from tests.fixtures import meeting_media as samples
from tests.integration.meeting_world import World, build_world, call, create_meeting
from tests.integration.project_purge_helpers import clean_conversations, wait_on_lock

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

type Step = Callable[[AsyncSession], Awaitable[None]]

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
MP3 = samples.mp3()
UNREADABLE = {"status": "failed", "error": "unreadable"}


@pytest.fixture
async def world(db_session: AsyncSession, upload_dir: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    return await build_world(db_session, "LHS")


@pytest.fixture
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    return target


def _recording(meeting: Meeting, author_id: int, disk_filename: str) -> Attachment:
    return Attachment(
        container_type="Meeting",
        container_id=meeting.id,
        filename="playback.mp3",
        disk_filename=disk_filename,
        content_type="audio/mpeg",
        filesize=10,
        author_id=author_id,
    )


def _files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


async def _upload(client: AsyncClient, world: World, number: int, name: str = "call.mp3"):
    files = {"file": (name, MP3, "audio/mpeg")}
    return await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)


async def _meeting(client: AsyncClient, world: World, *, media: bool = True, **fields: object) -> int:
    number = int((await create_meeting(client, world, **fields))["number"])
    if media:
        resp = await _upload(client, world, number)
        assert resp.status_code == 201, resp.text
    return number


async def _row(db: AsyncSession, world: World, number: int) -> Meeting:
    stmt = select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number)
    meeting = await db.scalar(stmt.execution_options(populate_existing=True))
    assert meeting is not None
    return meeting


async def _hold(client: AsyncClient, world: World, number: int, *, on: bool = True) -> None:
    method = "PUT" if on else "DELETE"
    resp = await call(client, world, "admin", method, f"{world.base}{number}/legal-hold/")
    assert (resp.status_code, resp.json()["legal_hold"]) == (200, on), resp.text


# ---------------------------------------------------------------------------
# The project
# ---------------------------------------------------------------------------


async def test_a_project_with_a_held_conversation_is_not_deleted(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world, media=False)
    chat = await conversations.create(db_session, kind="chat", project_id=world.project.id, access="members")
    chat.legal_hold = True
    await db_session.commit()
    await _hold(client, world, number)
    url = f"/api/v1/projects/{world.project.key}/"

    refused = await call(client, world, "admin", "DELETE", url)
    assert refused.status_code == 409, refused.text
    error = refused.json()["errors"][0]
    assert error["code"] == "conversation_on_hold"
    assert error["details"] == {
        "held": [{"kind": "chat", "number": chat.number}, {"kind": "meeting", "number": number}],
        "total": 2,
    }
    await db_session.refresh(world.project)
    assert world.project.deleting_at is None

    # One hold is enough, and another project's hold is not this one's business.
    await _hold(client, world, number, on=False)
    assert (await call(client, world, "admin", "DELETE", url)).status_code == 409
    chat.legal_hold = False
    elsewhere = ProjectFactory.build(key="LHSELSE", identifier="lhselse", name="Elsewhere")
    db_session.add(elsewhere)
    await db_session.flush()
    other = await conversations.create(db_session, kind="chat", project_id=elsewhere.id, access="members")
    other.legal_hold = True
    await db_session.commit()
    assert (await call(client, world, "admin", "DELETE", url)).status_code == 204
    await db_session.refresh(world.project)
    assert world.project.deleting_at is not None


async def _later_is_refused(engine: AsyncEngine, hold: Step, removal: Step, hold_first: bool) -> tuple[str, ...]:
    """Run both in transactions of their own, the second while the first is open; what the second was refused with."""
    make = async_sessionmaker(engine, expire_on_commit=False)
    first, second = (hold, removal) if hold_first else (removal, hold)
    async with make() as earlier, make() as later:
        await first(earlier)
        pid = await later.scalar(text("SELECT pg_backend_pid()"))
        waiting = asyncio.create_task(second(later))
        await wait_on_lock(engine, pid)
        await earlier.commit()
        try:
            await asyncio.wait_for(waiting, timeout=5)
        except AppError as exc:
            await later.rollback()
            return (exc.code,)
        await later.commit()
    return ()


@asynccontextmanager
async def _committed(engine: AsyncEngine, low: str) -> AsyncIterator[tuple[Project, User]]:
    """A project with both modules and an administrator that other connections see; removed afterwards."""
    make = async_sessionmaker(engine, expire_on_commit=False)
    project = ProjectFactory.build(key=low.upper(), identifier=low, name="Race")
    admin = AdminUserFactory.build(login=f"{low}_admin")
    async with make.begin() as session:
        session.add_all((project, admin))
        await session.flush()
        session.add_all(EnabledModule(project_id=project.id, name=name) for name in ("conversations", "meetings"))
    try:
        yield project, admin
    finally:
        async with make.begin() as session:
            await clean_conversations(session, project.id)
            await session.execute(
                delete(ProjectKeyRefreshRequest).where(ProjectKeyRefreshRequest.project_id == project.id)
            )
            await session.execute(delete(Meeting).where(Meeting.project_id == project.id))
            await session.execute(delete(Attachment).where(Attachment.author_id == admin.id))
            await session.execute(delete(Project).where(Project.id == project.id))
            await session.execute(delete(User).where(User.id == admin.id))


def _set_hold(conversation_id: int, admin: User) -> Step:
    async def step(session: AsyncSession) -> None:
        await conversations.set_legal_hold(session, await conversations.get(session, conversation_id), admin, held=True)

    return step


@pytest.mark.serial
@pytest.mark.parametrize("hold_first", [True, False])
async def test_of_a_hold_and_a_project_delete_the_later_is_refused(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, hold_first: bool
) -> None:
    monkeypatch.setattr(project_purge, "publish", lambda _: None)
    make = async_sessionmaker(db_engine, expire_on_commit=False)
    async with _committed(db_engine, "lhrace") as (project, admin):
        async with make.begin() as session:
            chat = await conversations.create(session, kind="chat", project_id=project.id, access="members")

        async def remove(session: AsyncSession) -> None:
            await project_purge.request_purge(session, project, admin, None)

        refused = await _later_is_refused(db_engine, _set_hold(chat.id, admin), remove, hold_first)
        assert refused == (("conversation_on_hold",) if hold_first else ("not_found",))
        async with make() as check:
            stored = await check.get_one(Project, project.id)
            assert (await conversations.get(check, chat.id)).legal_hold is hold_first
            assert (stored.deleting_at is None) is hold_first


@pytest.mark.serial
@pytest.mark.parametrize("hold_first", [True, False])
async def test_a_hold_and_the_delete_of_a_recording_wait_for_each_other(
    db_engine: AsyncEngine, upload_dir: Path, hold_first: bool
) -> None:
    make = async_sessionmaker(db_engine, expire_on_commit=False)
    async with _committed(db_engine, "lhmedia") as (project, admin):
        async with make.begin() as session:
            meeting = await add_meeting(session, project_id=project.id, author_id=admin.id)
            recording = _recording(meeting, admin.id, "meeting-media/race.mp3")
            session.add(recording)
            await session.flush()
            meeting.media_attachment_id = recording.id

        async def remove(session: AsyncSession) -> None:
            await MeetingMediaService().delete(session, await session.get_one(Meeting, meeting.id), admin)

        refused = await _later_is_refused(db_engine, _set_hold(meeting.conversation_id, admin), remove, hold_first)
        assert refused == (("conversation_on_hold",) if hold_first else ())
        async with make() as check:
            stored = await check.get_one(Meeting, meeting.id)
            assert (stored.media_attachment_id is not None) is hold_first
            assert (await conversations.get(check, meeting.conversation_id)).legal_hold is True


# ---------------------------------------------------------------------------
# The recording
# ---------------------------------------------------------------------------


async def test_the_retention_passes_a_held_recording_by(
    client: AsyncClient, world: World, db_session: AsyncSession, upload_dir: Path
) -> None:
    long_ago = {"starts_at": (NOW - timedelta(days=90)).isoformat(), "timezone": "UTC"}
    held, other = await _meeting(client, world, **long_ago), await _meeting(client, world, **long_ago)
    await _hold(client, world, held)
    world.project.settings = {**(world.project.settings or {}), "meeting_media_retention_days": 30}
    await db_session.commit()

    service = MeetingMediaService()
    assert await service.expire(db_session, NOW) == 1
    await db_session.commit()
    kept = await _row(db_session, world, held)
    assert kept.media_attachment_id is not None and kept.media_deleted_at is None
    assert (await _row(db_session, world, other)).media_attachment_id is None
    assert len(_files(upload_dir)) == 1

    await _hold(client, world, held, on=False)
    assert await service.expire(db_session, NOW) == 1
    await db_session.commit()
    assert _files(upload_dir) == []


async def test_nobody_deletes_or_replaces_a_held_recording(
    client: AsyncClient, world: World, db_session: AsyncSession, upload_dir: Path
) -> None:
    number = await _meeting(client, world)
    before, files = (await _row(db_session, world, number)).media_attachment_id, _files(upload_dir)
    await _hold(client, world, number)
    media = f"{world.base}{number}/media/"
    # Who may not manage the project is not told of the hold.
    for resp, code in (
        (await call(client, world, "author", "DELETE", media), "conflict"),
        (await call(client, world, "admin", "DELETE", media), "conversation_on_hold"),
        (await _upload(client, world, number, "again.mp3"), "conflict"),
    ):
        assert (resp.status_code, resp.json()["errors"][0]["code"]) == (409, code), resp.text
    # The general attachment route knows no recordings, held or not.
    assert (await call(client, world, "admin", "DELETE", f"/api/v1/attachments/{before}/")).status_code == 404
    assert (await _row(db_session, world, number)).media_attachment_id == before
    assert _files(upload_dir) == files

    await _hold(client, world, number, on=False)
    assert (await call(client, world, "author", "DELETE", media)).status_code == 200
    assert _files(upload_dir) == []


async def test_a_hold_set_while_the_upload_arrives_still_keeps_the_recording(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    upload_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from specivo.api.v1 import meeting_media

    number = await _meeting(client, world)
    before = (await _row(db_session, world, number)).media_attachment_id
    receive = meeting_media.receive

    async def slow(*args, **kwargs):
        received = await receive(*args, **kwargs)
        conversation = await conversations.get(db_session, (await _row(db_session, world, number)).conversation_id)
        conversation.legal_hold = True
        await db_session.commit()
        return received

    monkeypatch.setattr(meeting_media, "receive", slow)
    refused = await _upload(client, world, number, "again.mp3")
    assert refused.status_code == 409, refused.text
    assert (await _row(db_session, world, number)).media_attachment_id == before
    assert len(_files(upload_dir)) == 1


async def test_a_held_meeting_takes_its_first_recording(client: AsyncClient, world: World) -> None:
    number = await _meeting(client, world, media=False)
    await _hold(client, world, number)
    assert (await _upload(client, world, number)).status_code == 201
    assert (await _upload(client, world, number)).status_code == 409


async def test_a_held_recording_the_worker_rejects_is_kept_to_download(
    client: AsyncClient, world: World, db_session: AsyncSession, upload_dir: Path
) -> None:
    held, other = await _meeting(client, world), await _meeting(client, world)
    await _hold(client, world, held)
    for number in (held, other):
        meeting = await _row(db_session, world, number)
        assert meeting.media_attachment_id is not None
        assert await apply_result(db_session, meeting.id, meeting.media_attachment_id, UNREADABLE, utcnow())
        await db_session.commit()
    assert (await _row(db_session, world, other)).media_attachment_id is None
    assert len(_files(upload_dir)) == 1

    got = (await call(client, world, "member", "GET", f"{world.base}{held}/")).json()
    assert got["media"] is not None and got["media_rejected"] is False
    played = await call(client, world, "member", "GET", f"{world.base}{held}/media/stream/")
    assert (played.status_code, played.json()["errors"][0]["code"]) == (409, "media_download_only")
    saved = await call(client, world, "member", "GET", f"{world.base}{held}/media/download/")
    assert (saved.status_code, saved.content) == (200, MP3)


async def _with_copy(client: AsyncClient, db: AsyncSession, world: World) -> tuple[Meeting, int, int]:
    """A meeting whose recording is a playback copy that asked to replace the original kept next to it."""
    number = await _meeting(client, world)
    meeting = await _row(db, world, number)
    original = await db.get_one(Attachment, meeting.media_attachment_id)
    copy = _recording(meeting, world.user("author").id, "meeting-media/copy.mp3")
    db.add(copy)
    await db.flush()
    meeting.media_attachment_id, meeting.media_original_attachment_id = copy.id, original.id
    db.add(
        SpeechJob(
            meeting_id=meeting.id,
            project_id=world.project.id,
            kind=KIND_CONVERT,
            status="succeeded",
            client_ref=f"hold-{meeting.id}",
            result=RESULT_STORED,
            attachment_id=original.id,
            options={"playback_copy": "replace_original"},
        )
    )
    await db.commit()
    return meeting, copy.id, original.id


async def test_a_hold_keeps_the_original_next_to_its_playback_copy(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    meeting, _copy, original = await _with_copy(client, db_session, world)
    await _hold(client, world, meeting.number)
    meeting = await _row(db_session, world, meeting.number)
    assert await playback_copy.drop_replaced_original(db_session, meeting) is False
    assert meeting.media_original_attachment_id == original
    await _hold(client, world, meeting.number, on=False)
    assert await playback_copy.drop_replaced_original(db_session, meeting) is True


async def test_a_rejected_copy_gives_a_held_meeting_its_original_back(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    meeting, copy, original = await _with_copy(client, db_session, world)
    await _hold(client, world, meeting.number)
    assert await apply_result(db_session, meeting.id, copy, UNREADABLE, utcnow())
    await db_session.commit()
    meeting = await _row(db_session, world, meeting.number)
    assert (meeting.media_attachment_id, meeting.media_original_attachment_id) == (original, None)
