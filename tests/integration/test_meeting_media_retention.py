"""Meeting media retention: the boundary with explicit dates, idempotency, ``media_url`` only, the audit row.

Runs ``MeetingMediaService.expire`` with a fixed "now"; the task around it
(schedule, lock) is covered in ``tests/unit/test_meeting_media_task.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Passage
from specivo.models.meeting import Meeting
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import attachment_service
from specivo.services.meeting_media_service import MeetingMediaService
from specivo.testing.conftest_base import only_own_audit_rows
from tests.fixtures import meeting_media as samples
from tests.integration.meeting_world import World, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
VTT = b"WEBVTT\n\n00:00:01.000 --> 00:00:04.000\n<v Alex Kim>We ship on Friday.</v>\n"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MMR")


@pytest.fixture
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    return target


def _files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file()) if root.exists() else []


async def _meeting_held(
    client: AsyncClient, world: World, held: datetime, *, media: bool = True, **fields: object
) -> int:
    created = await create_meeting(client, world, starts_at=held.isoformat(), timezone="UTC", **fields)
    number = int(created["number"])
    if media:
        resp = await call(
            client,
            world,
            "author",
            "POST",
            f"{world.base}{number}/media/",
            files={"file": ("call.mp3", samples.mp3(), "audio/mpeg")},
        )
        assert resp.status_code == 201, resp.text
    return number


async def _get(db: AsyncSession, world: World, number: int) -> Meeting:
    stmt = select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number)
    meeting = await db.scalar(stmt.execution_options(populate_existing=True))
    assert meeting is not None
    return meeting


async def _set_retention(db: AsyncSession, world: World, days: object) -> None:
    world.project.settings = {**(world.project.settings or {}), "meeting_media_retention_days": days}
    await db.commit()


async def test_retention_deletes_past_the_boundary_and_runs_twice(
    client: AsyncClient, world: World, db_session: AsyncSession, upload_dir: Path
) -> None:
    old = await _meeting_held(client, world, NOW - timedelta(days=31))
    recent = await _meeting_held(client, world, NOW - timedelta(days=29))
    # Started 31 days ago but ended 29 days ago: held 29 days ago, kept.
    long_one = await _meeting_held(
        client, world, NOW - timedelta(days=31), ends_at=(NOW - timedelta(days=29)).isoformat()
    )
    link_only = await _meeting_held(
        client, world, NOW - timedelta(days=60), media=False, media_url="https://recordings.example.com/a"
    )
    imported = await call(
        client, world, "author", "POST", f"{world.base}{old}/transcript/", files={"file": ("c.vtt", VTT, "text/vtt")}
    )
    assert imported.status_code == 201
    assert len(_files(upload_dir)) == 3
    await _set_retention(db_session, world, 30)

    service = MeetingMediaService()
    assert await service.expire(db_session, NOW) == 1
    await db_session.commit()

    expired = await _get(db_session, world, old)
    assert expired.media_attachment_id is None
    assert expired.media_deleted_at is not None and expired.media_deleted_by_id is None
    passages = (
        await db_session.execute(
            select(Passage.start_ms, Passage.end_ms).where(Passage.conversation_id == expired.conversation_id)
        )
    ).all()
    assert [tuple(p) for p in passages] == [(1000, 4000)]
    for number in (recent, long_one):
        kept = await _get(db_session, world, number)
        assert kept.media_attachment_id is not None and kept.media_deleted_at is None
    untouched = await _get(db_session, world, link_only)
    assert untouched.media_url == "https://recordings.example.com/a" and untouched.media_deleted_at is None
    assert len(_files(upload_dir)) == 2

    deleted_at = expired.media_deleted_at
    assert await service.expire(db_session, NOW) == 0
    await db_session.commit()
    assert (await _get(db_session, world, old)).media_deleted_at == deleted_at
    assert len(_files(upload_dir)) == 2

    rows = list(
        (
            await db_session.execute(
                only_own_audit_rows(
                    select(SecurityAuditLog).where(
                        SecurityAuditLog.event_type == "meeting_media_expired",
                        SecurityAuditLog.project_id == world.project.id,
                    )
                )
            )
        ).scalars()
    )
    assert len(rows) == 1
    assert rows[0].user_id is None and rows[0].details == {"number": old, "retention_days": 30}

    meeting = await call(client, world, "member", "GET", f"{world.base}{old}/")
    assert meeting.json()["media"] is None and meeting.json()["media_deleted_by"] is None


@pytest.mark.parametrize("days", [0, None, "30", True, -5])
async def test_no_usable_retention_keeps_everything(
    client: AsyncClient, world: World, db_session: AsyncSession, upload_dir: Path, days: object
) -> None:
    number = await _meeting_held(client, world, NOW - timedelta(days=400))
    await _set_retention(db_session, world, days)
    assert await MeetingMediaService().expire(db_session, NOW) == 0
    assert (await _get(db_session, world, number)).media_attachment_id is not None
    assert len(_files(upload_dir)) == 1


async def test_the_boundary_is_exact_and_projects_keep_their_own_setting(
    client: AsyncClient, world: World, db_session: AsyncSession, upload_dir: Path
) -> None:
    on_it = await _meeting_held(client, world, NOW - timedelta(days=30))
    past_it = await _meeting_held(client, world, NOW - timedelta(days=30, seconds=1))
    await _set_retention(db_session, world, 30)
    # The other project keeps recordings (no setting), however old.
    other_world = World(world.prefix, world.other, world.project, world.users, world.keys, 0, 0, 0)
    created = await create_meeting(
        client, other_world, who="scoped", starts_at=(NOW - timedelta(days=400)).isoformat(), timezone="UTC"
    )
    other = await call(
        client,
        other_world,
        "scoped",
        "POST",
        f"{other_world.base}{created['number']}/media/",
        files={"file": ("call.mp3", samples.mp3(), "audio/mpeg")},
    )
    assert other.status_code == 201, other.text

    assert await MeetingMediaService().expire(db_session, NOW) == 1
    await db_session.commit()
    assert (await _get(db_session, world, on_it)).media_attachment_id is not None
    assert (await _get(db_session, world, past_it)).media_attachment_id is None
    assert len(_files(upload_dir)) == 2
