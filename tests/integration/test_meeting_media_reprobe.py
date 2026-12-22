"""Probing recordings again whose metadata probe ended for good: the service and the command line.

The bulk scope takes ``failed: gave_up`` and every ``unavailable`` reason and
nothing else; one meeting's scope takes any final failed or unavailable
state, ``unreadable`` and ``ffprobe_crashed`` included. Attempts are reset,
nothing pending is reset or queued twice, at most a batch is queued at once
and the hourly sweep picks up the rest, a crashed recording stays download
only until a probe succeeds, and every request writes one audit row.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.meeting import Meeting
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import attachment_service, meeting_media_probe, meeting_media_reprobe
from specivo.services.meeting_media_access import download_only
from specivo.services.meeting_media_probe import apply_result, claim, due_for_probe, give_up, pending_probes
from specivo.services.meeting_media_reprobe import ReprobeScope, count_bulk, request_reprobe
from specivo.testing.conftest_base import only_own_audit_rows
from tests.fixtures import meeting_media as samples
from tests.integration.meeting_world import World, build_world, call, create_meeting

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

CONTENT = samples.mp3(16 * 1024)
EVENT = "meeting_media_reprobe_requested"
OK_RESULT = {
    "status": "ok",
    "duration_ms": 1000,
    "probe": {"container": "mp3", "streams": [{"type": "audio", "codec": "mp3"}]},
}


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MRP")


@pytest.fixture(autouse=True)
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    return target


@pytest.fixture(autouse=True)
def reprobed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """The probes a "probe again" queued (uploads queue theirs too), passed on to the real queue."""
    out: list[tuple[int, int]] = []
    real = meeting_media_reprobe.queue_on_commit

    def _record(session: AsyncSession, items: list[tuple[int, int]]) -> None:
        out.extend(items)
        real(session, items)

    monkeypatch.setattr(meeting_media_reprobe, "queue_on_commit", _record)
    return out


@pytest.fixture(autouse=True)
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """Probes handed to the broker after a commit are recorded here instead."""
    out: list[tuple[int, int]] = []
    monkeypatch.setattr(meeting_media_probe, "queue_probes", lambda items: out.extend(items) or len(items))
    return out


async def _recording(
    client: AsyncClient, world: World, db: AsyncSession, status: str | None, error: str | None = None
) -> Meeting:
    """A meeting with an uploaded MP3 whose probe state is *status* (and *error*), five attempts spent."""
    number = int((await create_meeting(client, world))["number"])
    files = {"file": ("weekly sync.mp3", CONTENT, "audio/mpeg")}
    resp = await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)
    assert resp.status_code == 201, resp.text
    probe: dict[str, Any] | None = {"attempts": 5, "queued_at": utcnow().isoformat()}
    if error:
        probe = {"error": error, "attempts": 5, "at": "2026-12-01T03:00:00+00:00"}
    elif status == "ok":
        probe = {"container": "mp3", "streams": []}
    await db.execute(
        update(Meeting)
        .where(Meeting.project_id == world.project.id, Meeting.number == number)
        .values(media_probe_status=status, media_probe=probe, media_playable="unknown")
    )
    await db.commit()
    return await _row(db, world, number)


async def _row(db: AsyncSession, world: World, number: int) -> Meeting:
    meeting = await db.scalar(
        select(Meeting)
        .where(Meeting.project_id == world.project.id, Meeting.number == number)
        .execution_options(populate_existing=True)
    )
    assert meeting is not None
    return meeting


def _handed_over(db: AsyncSession, sent: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """What the probe queue holds: still on the transaction, or handed over if a commit was a real one."""
    return pending_probes(db) + sent


async def _audit_rows(db: AsyncSession) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(SecurityAuditLog.event_type == EVENT).order_by(SecurityAuditLog.id)
    return list((await db.execute(only_own_audit_rows(stmt))).scalars())


async def test_bulk_takes_gave_up_and_every_unavailable_reason_and_nothing_else(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    reprobed: list[tuple[int, int]],
    sent: list[tuple[int, int]],
) -> None:
    taken = [
        await _recording(client, world, db_session, "failed", "gave_up"),
        await _recording(client, world, db_session, "unavailable", "ffprobe_not_found"),
        await _recording(client, world, db_session, "unavailable", "sandbox_unavailable"),
    ]
    left = {
        "unreadable": await _recording(client, world, db_session, "failed", "unreadable"),
        "crashed": await _recording(client, world, db_session, "failed", "ffprobe_crashed"),
        "timeout": await _recording(client, world, db_session, "failed", "timeout"),
        "ok": await _recording(client, world, db_session, "ok"),
        "pending": await _recording(client, world, db_session, "pending"),
    }
    before = {name: (m.media_probe_status, m.media_probe) for name, m in left.items()}
    assert await count_bulk(db_session) == len(taken)

    result = await request_reprobe(db_session, ReprobeScope(), world.user("admin"))
    await db_session.commit()

    assert (result.count, result.queued) == (3, 3)
    for meeting in taken:
        row = await _row(db_session, world, meeting.number)
        assert row.media_probe_status == "pending"
        # Queued now: stamped, so the sweep does not queue it a second time meanwhile.
        assert set(row.media_probe) == {"attempts", "queued_at"} and row.media_probe["attempts"] == 0
        assert row.media_playable is None and row.media_duration_ms is None
    for name, meeting in left.items():
        row = await _row(db_session, world, meeting.number)
        assert (row.media_probe_status, row.media_probe) == before[name], name
    assert sorted(reprobed) == sorted((m.id, m.media_attachment_id) for m in taken)
    assert set(reprobed) <= set(_handed_over(db_session, sent))
    assert await count_bulk(db_session) == 0


async def test_a_reset_recording_gets_probed_like_an_upload(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    meeting = await _recording(client, world, db_session, "failed", "gave_up")
    assert meeting.media_attachment_id is not None
    # Given up: the worker's claim refuses it and the sweep never comes back to it.
    assert await claim(db_session, meeting.id, meeting.media_attachment_id, utcnow()) is None
    await request_reprobe(db_session, ReprobeScope(), world.user("admin"))
    assert await claim(db_session, meeting.id, meeting.media_attachment_id, utcnow()) is not None
    assert await apply_result(db_session, meeting.id, meeting.media_attachment_id, OK_RESULT, utcnow())
    row = await _row(db_session, world, meeting.number)
    assert row.media_probe_status == "ok" and row.media_duration_ms == 1000


async def test_one_meeting_takes_unreadable_and_crashed_but_not_a_stored_or_pending_probe(
    client: AsyncClient, world: World, db_session: AsyncSession, reprobed: list[tuple[int, int]]
) -> None:
    admin = world.user("admin")
    for error in ("unreadable", "ffprobe_crashed", "gave_up", "outside_media_dir"):
        meeting = await _recording(client, world, db_session, "failed", error)
        result = await request_reprobe(db_session, ReprobeScope(meeting), admin)
        assert (result.count, result.queued) == (1, 1), error
        assert (await _row(db_session, world, meeting.number)).media_probe_status == "pending"
        assert (meeting.id, meeting.media_attachment_id) in reprobed
    for status in ("ok", "pending"):
        meeting = await _recording(client, world, db_session, status)
        state = meeting.media_probe
        result = await request_reprobe(db_session, ReprobeScope(meeting), admin)
        assert (result.count, result.queued) == (0, 0), status
        row = await _row(db_session, world, meeting.number)
        assert (row.media_probe_status, row.media_probe) == (status, state)


async def test_asking_twice_resets_and_queues_nothing_twice(
    client: AsyncClient, world: World, db_session: AsyncSession, reprobed: list[tuple[int, int]]
) -> None:
    meeting = await _recording(client, world, db_session, "unavailable", "ffprobe_not_found")
    admin = world.user("admin")
    assert (await request_reprobe(db_session, ReprobeScope(), admin)).count == 1
    assert meeting.media_attachment_id is not None
    await claim(db_session, meeting.id, meeting.media_attachment_id, utcnow())
    claimed = (await _row(db_session, world, meeting.number)).media_probe
    assert (await request_reprobe(db_session, ReprobeScope(), admin)).count == 0
    assert (await request_reprobe(db_session, ReprobeScope(meeting), admin)).count == 0
    assert (await _row(db_session, world, meeting.number)).media_probe == claimed
    assert reprobed.count((meeting.id, meeting.media_attachment_id)) == 1


async def test_a_large_scope_queues_one_batch_and_the_sweep_takes_the_rest(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    reprobed: list[tuple[int, int]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(meeting_media_reprobe, "SWEEP_BATCH", 2)
    meetings = [await _recording(client, world, db_session, "failed", "gave_up") for _ in range(3)]
    result = await request_reprobe(db_session, ReprobeScope(), world.user("admin"))
    await db_session.commit()
    assert (result.count, result.queued) == (3, 2)
    queued = list(reprobed)
    assert len(queued) == 2
    (rest,) = [m for m in meetings if (m.id, m.media_attachment_id) not in queued]
    # Never queued (no queued_at): the sweep treats it as lost once the upload is ten minutes old.
    assert (await _row(db_session, world, rest.number)).media_probe == {"attempts": 0}
    later = utcnow() + timedelta(minutes=11)
    assert (rest.id, rest.media_attachment_id) in await due_for_probe(db_session, later, 1000)
    # The queued ones carry queued_at: not taken again before ten minutes.
    assert not set(queued) & set(await due_for_probe(db_session, utcnow(), 1000))
    assert await give_up(db_session, later) == 0


async def test_a_crashed_recording_stays_download_only_until_a_probe_succeeds(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    meeting = await _recording(client, world, db_session, "failed", "ffprobe_crashed")
    assert meeting.media_attachment_id is not None
    ids = (meeting.id, meeting.media_attachment_id)
    assert download_only(meeting)
    await request_reprobe(db_session, ReprobeScope(meeting), world.user("admin"))
    row = await _row(db_session, world, meeting.number)
    assert row.media_probe["download_only"] is True and row.media_probe["attempts"] == 0
    assert download_only(row)
    media = (await call(client, world, "member", "GET", f"{world.base}{meeting.number}/")).json()["media"]
    assert media["download_only"] is True and media["url"] is None

    # Claimed, then failed for another reason: still download only.
    await claim(db_session, *ids, utcnow())
    assert download_only(await _row(db_session, world, meeting.number))
    await apply_result(db_session, *ids, {"status": "failed", "error": "timeout"}, utcnow())
    row = await _row(db_session, world, meeting.number)
    assert row.media_probe["error"] == "timeout" and download_only(row)

    # Given up after that: still download only, and asking again keeps the mark.
    lost = {"attempts": 5, "queued_at": (utcnow() - timedelta(hours=1)).isoformat(), "download_only": True}
    await db_session.execute(
        update(Meeting).where(Meeting.id == meeting.id).values(media_probe_status="pending", media_probe=lost)
    )
    assert await give_up(db_session, utcnow()) >= 1
    row = await _row(db_session, world, meeting.number)
    assert row.media_probe["error"] == "gave_up" and download_only(row)
    # The bulk scope leaves a once-crashed file alone; only its meeting's own action takes it.
    assert await count_bulk(db_session) == 0
    assert (await request_reprobe(db_session, ReprobeScope(), world.user("admin"))).count == 0
    await request_reprobe(db_session, ReprobeScope(meeting), world.user("admin"))
    assert (await _row(db_session, world, meeting.number)).media_probe["download_only"] is True

    # Unavailable on the next try: still download only.
    await claim(db_session, *ids, utcnow())
    await apply_result(db_session, *ids, {"status": "unavailable", "error": "ffprobe_not_found"}, utcnow())
    row = await _row(db_session, world, meeting.number)
    assert row.media_probe_status == "unavailable" and download_only(row)

    # A probe that succeeds drops it, audited.
    await request_reprobe(db_session, ReprobeScope(meeting), world.user("admin"))
    await claim(db_session, *ids, utcnow())
    assert await apply_result(db_session, *ids, OK_RESULT, utcnow())
    await db_session.flush()
    row = await _row(db_session, world, meeting.number)
    assert row.media_probe_status == "ok" and not download_only(row)
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.event_type == "meeting_media_download_only_lifted", SecurityAuditLog.resource_id == meeting.id
    )
    lifted = list((await db_session.execute(only_own_audit_rows(stmt))).scalars())
    assert [(r.user_id, r.details) for r in lifted] == [
        (None, {"number": meeting.number, "attachment_id": meeting.media_attachment_id})
    ]


async def test_a_legacy_unreadable_upload_probed_again_is_discarded_like_on_upload(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    meeting = await _recording(client, world, db_session, "failed", "unreadable")
    assert meeting.media_attachment_id is not None
    ids = (meeting.id, meeting.media_attachment_id)
    await request_reprobe(db_session, ReprobeScope(meeting), world.user("admin"))
    await claim(db_session, *ids, utcnow())
    await apply_result(db_session, *ids, {"status": "failed", "error": "unreadable"}, utcnow())
    await db_session.flush()
    row = await _row(db_session, world, meeting.number)
    assert row.media_attachment_id is None and row.media_probe["rejected"] is True
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.event_type == "meeting_media_rejected", SecurityAuditLog.resource_id == meeting.id
    )
    assert len(list((await db_session.execute(only_own_audit_rows(stmt))).scalars())) == 1


async def test_a_discarded_crashed_upload_keeps_no_mark(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    meeting = await _recording(client, world, db_session, "failed", "ffprobe_crashed")
    assert meeting.media_attachment_id is not None
    ids = (meeting.id, meeting.media_attachment_id)
    await request_reprobe(db_session, ReprobeScope(meeting), world.user("admin"))
    await claim(db_session, *ids, utcnow())
    await apply_result(db_session, *ids, {"status": "failed", "error": "no_audio_stream"}, utcnow())
    row = await _row(db_session, world, meeting.number)
    assert row.media_attachment_id is None
    assert "download_only" not in row.media_probe and not download_only(row)


async def test_a_discarded_upload_is_never_in_scope(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    meeting = await _recording(client, world, db_session, "failed", "gave_up")
    await db_session.execute(update(Meeting).where(Meeting.id == meeting.id).values(media_attachment_id=None))
    assert await count_bulk(db_session) == 0
    assert (await request_reprobe(db_session, ReprobeScope(meeting), world.user("admin"))).count == 0


async def test_each_request_writes_one_audit_row(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    admin = world.user("admin")
    meeting = await _recording(client, world, db_session, "failed", "unreadable")
    await _recording(client, world, db_session, "unavailable", "ffprobe_not_found")
    await request_reprobe(db_session, ReprobeScope(), admin)
    await request_reprobe(db_session, ReprobeScope(meeting), admin)
    await request_reprobe(db_session, ReprobeScope(), admin)  # nothing left: still recorded
    await db_session.commit()
    rows = await _audit_rows(db_session)
    assert [r.details for r in rows] == [
        {"scope": "all", "count": 1, "queued": 1},
        {"scope": "meeting", "count": 1, "queued": 1, "meeting_id": meeting.id, "number": meeting.number},
        {"scope": "all", "count": 0, "queued": 0},
    ]
    assert {r.user_id for r in rows} == {admin.id}
    assert (rows[1].resource_type, rows[1].resource_id, rows[1].project_id) == ("meeting", meeting.id, world.project.id)
    assert rows[0].resource_id is None and rows[0].project_id is None


async def test_the_command_line_probes_the_bulk_scope_and_prints_the_count(
    client: AsyncClient,
    world: World,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from specivo.cli import reprobe_media
    from specivo.core import database

    @asynccontextmanager
    async def _session() -> AsyncIterator[AsyncSession]:
        yield db_session

    monkeypatch.setattr(database, "get_session_factory", lambda: _session)
    taken = await _recording(client, world, db_session, "failed", "gave_up")
    await _recording(client, world, db_session, "failed", "ffprobe_crashed")
    caplog.set_level(logging.INFO, logger="specivo.cli.reprobe_media")

    assert await reprobe_media._main(count_only=True) == 0
    assert "Recordings to probe again: 1. Nothing was changed." in caplog.text
    assert (await _row(db_session, world, taken.number)).media_probe_status == "failed"

    assert await reprobe_media._main(count_only=False) == 0
    assert "Reset 1 recordings to pending; queued 1 probes now." in caplog.text
    assert (await _row(db_session, world, taken.number)).media_probe_status == "pending"
    rows = await _audit_rows(db_session)
    assert [(r.user_id, r.details) for r in rows] == [(None, {"scope": "all", "count": 1, "queued": 1, "cli": True})]

    assert await reprobe_media._main(count_only=False) == 0
    assert "No recording needed a new probe." in caplog.text
