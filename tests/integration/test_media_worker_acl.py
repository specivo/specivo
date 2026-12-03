"""The isolated media worker's Valkey ACL user, against the real Valkey of the test stack, and a real worker.

The user gets exactly the rules the bundled Valkey writes
(``media_acl_rules``). With it, everything outside the media queue and the
``media:*`` keys is refused: other keys (sessions, tokens, caches), pushing
to the main workers' queue, pub/sub, key listing and server commands. A real
Celery worker started with only those credentials (and
``SPECIVO_MEDIA_WORKER=1``) still takes a probe from the media queue, and the
main side collects the result and stores it on the meeting row.

Serial: it adds an ACL user to the shared test Valkey and starts a worker
process that consumes the media queue.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest
import redis
from httpx import AsyncClient
from redis.exceptions import NoPermissionError, ResponseError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core import media_tools
from specivo.core.media_tools import MEDIA_VALKEY_USER, TOOLS_REPORT_KEY, media_acl_rules
from specivo.core.utils import utcnow
from specivo.models.meeting import Meeting
from specivo.services import attachment_service, meeting_media_probe
from specivo.services.meeting_media_probe import apply_result, claim
from specivo.tasks import MEDIA_QUEUE, celery_app
from specivo.tasks.media import probe_media_file
from specivo.tasks.meetings import take_result
from tests.fixtures.media_samples import make, media_dir, needs_ffmpeg  # noqa: F401
from tests.integration.meeting_world import World, build_world, call, create_meeting, set_conversion

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

PASSWORD = "media-acl-test-" + uuid.uuid4().hex


def _broker_url() -> str:
    return str(celery_app.conf.broker_url)


def _media_url() -> str:
    """The broker URL with the media user's credentials instead of the main ones."""
    parts = urlsplit(_broker_url())
    netloc = f"{MEDIA_VALKEY_USER}:{PASSWORD}@{parts.hostname}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


@pytest.fixture
def media_user() -> Iterator[redis.Redis]:
    """The ACL user, as the bundled Valkey creates it; a client logged in as it."""
    admin = redis.Redis.from_url(_broker_url())
    admin.execute_command(
        "ACL", "SETUSER", MEDIA_VALKEY_USER, "reset", "on", f">{PASSWORD}", *media_acl_rules("media").split()
    )
    client = redis.Redis.from_url(_media_url())
    try:
        yield client
    finally:
        client.close()
        admin.execute_command("ACL", "DELUSER", MEDIA_VALKEY_USER)
        admin.close()


def _refused(call_: object) -> None:
    with pytest.raises((NoPermissionError, ResponseError)) as raised:
        call_()  # type: ignore[operator]
    assert "NOPERM" in str(raised.value) or "permission" in str(raised.value).lower()


async def test_the_media_user_reaches_nothing_but_its_queue_and_keys(
    media_user: redis.Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = redis.Redis.from_url(_broker_url())
    try:
        admin.set("specivo:session:abc", "secret")
        admin.set("sso:jwks:https://idp.example.com", "{}")
    finally:
        admin.close()

    # Other keys: neither read nor written.
    _refused(lambda: media_user.get("specivo:session:abc"))
    _refused(lambda: media_user.set("sso:jwks:https://idp.example.com", "{forged}"))
    _refused(lambda: media_user.delete("specivo:session:abc"))
    # No work for the main workers: their queue and bindings are out of reach.
    _refused(lambda: media_user.lpush("celery", "{}"))
    _refused(lambda: media_user.sadd("_kombu.binding.celery", "x"))
    # Not even its own exchange's bindings, which decide where messages go.
    _refused(lambda: media_user.sadd("_kombu.binding.media", "celery\x06\x16\x06\x16celery"))
    _refused(lambda: media_user.smembers("_kombu.binding.media"))
    _refused(lambda: media_user.delete("_kombu.binding.media"))
    _refused(lambda: media_user.lpush("embeddings", "{}"))
    # No pub/sub (remote control, results), no listing, no server commands, no scripts.
    _refused(lambda: media_user.publish("celery-task-meta-x", "{}"))
    _refused(lambda: media_user.scan(0))
    _refused(lambda: media_user.keys("*"))
    _refused(lambda: media_user.config_get("*"))
    _refused(lambda: media_user.flushall())
    _refused(lambda: media_user.eval("return 1", 0))
    _refused(lambda: media_user.execute_command("ACL", "LIST"))

    # Its own: the media queue and its bindings, and media:* keys.
    assert media_user.lpush("media", "{}") == 1
    media_user.set("media:result:t1", "{}", ex=60)
    assert media_user.getdel("media:result:t1") == b"{}"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "MAC")


@pytest.fixture(autouse=True)
def conversion_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests are about the upload as it is played without conversion (see test_meeting_media_convert)."""
    set_conversion(monkeypatch, "off")


@pytest.fixture
def upload_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    target = tmp_path / "attachments"
    monkeypatch.setattr(attachment_service, "_upload_dir", target)
    monkeypatch.setattr(meeting_media_probe, "queue_probes", lambda items: len(items))
    media_tools.reset_media_tools()
    yield target
    media_tools.reset_media_tools()


def _start_worker(media_input: Path, home: Path, media_output: Path | None = None) -> subprocess.Popen[bytes]:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "REDIS_URL": _media_url(),
        "SPECIVO_MEDIA_WORKER": "1",
        "MEDIA_INPUT_DIR": str(media_input),
        "MEDIA_OUTPUT_DIR": str(media_output or home / "no-output"),
    }
    command = [
        sys.executable, "-m", "celery", "-A", "specivo.tasks", "worker", "--queues", MEDIA_QUEUE, "--pool", "solo",
        "--without-gossip", "--without-mingle", "--without-heartbeat", "--loglevel", "INFO",
    ]  # fmt: skip
    log = (home / "worker.log").open("wb")
    return subprocess.Popen(command, cwd=home, env=env, stdout=log, stderr=subprocess.STDOUT)


async def _wait_for(check: object, seconds: float) -> object:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()  # type: ignore[operator]
        if value:
            return value
        await asyncio.sleep(0.25)
    return None


@needs_ffmpeg
async def test_a_real_worker_with_only_the_media_user_probes_and_the_result_reaches_the_meeting(
    media_user: redis.Redis,
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
    tmp_path: Path,
) -> None:
    created = await create_meeting(client, world)
    number = int(created["number"])
    sample = await asyncio.to_thread(make(media_dir, "mp3").read_bytes)
    uploaded = await call(
        client,
        world,
        "author",
        "POST",
        f"{world.base}{number}/media/",
        files={"file": ("call.mp3", sample, "audio/mpeg")},
    )
    assert uploaded.status_code == 201, uploaded.text
    attachment_id = uploaded.json()["media"]["attachment_id"]
    meeting = await db_session.scalar(
        select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number)
    )
    assert meeting is not None
    version = (await call(client, world, "member", "GET", f"{world.base}{number}/")).json()["lock_version"]

    home = tmp_path / "worker"
    home.mkdir()
    worker = _start_worker(upload_dir / "meeting-media", home)
    try:
        admin = redis.Redis.from_url(_broker_url())
        try:
            assert await _wait_for(lambda: admin.exists(TOOLS_REPORT_KEY), 60), (home / "worker.log").read_text()
        finally:
            admin.close()

        name = await claim(db_session, meeting.id, attachment_id, utcnow())
        assert name is not None
        task_id = str(uuid.uuid4())
        probe_media_file.apply_async(args=[name], task_id=task_id)
        result = await _wait_for(lambda: take_result(task_id), 60)
        assert result, (home / "worker.log").read_text()
    finally:
        worker.terminate()
        worker.wait(timeout=30)

    log = (home / "worker.log").read_text()
    assert "NOPERM" not in log and "NoPermission" not in log, log
    assert await apply_result(db_session, meeting.id, attachment_id, result, utcnow())
    got = (await call(client, world, "member", "GET", f"{world.base}{number}/")).json()
    assert got["media"]["probe_status"] == "ok"
    assert got["media"]["playable"] == "yes"
    assert abs(got["media"]["duration_ms"] - 2000) <= 50
    assert got["lock_version"] == version


def _snapshot(root: Path) -> dict[str, tuple[int, float]]:
    return {str(p.relative_to(root)): (p.stat().st_size, p.stat().st_mtime) for p in root.rglob("*") if p.is_file()}


@needs_ffmpeg
async def test_a_real_worker_with_only_the_media_user_converts_into_its_output_area_only(
    media_user: redis.Redis,
    client: AsyncClient,
    world: World,
    upload_dir: Path,
    db_session: AsyncSession,
    media_dir: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from specivo.services import meeting_media_convert
    from specivo.services.meeting_media_convert import claim as claim_conversion
    from specivo.services.meeting_media_output import remove_output_dir
    from specivo.services.meeting_media_service import MeetingMediaService
    from specivo.tasks.media import convert_media_file

    monkeypatch.setattr(meeting_media_convert, "queue_conversions", lambda items: len(items))
    set_conversion(monkeypatch, "audio")
    created = await create_meeting(client, world)
    number = int(created["number"])
    sample = await asyncio.to_thread(make(media_dir, "h264").read_bytes)
    files = {"file": ("call.mp4", sample, "video/mp4")}
    uploaded = await call(client, world, "author", "POST", f"{world.base}{number}/media/", files=files)
    assert uploaded.status_code == 201, uploaded.text
    meeting = await db_session.scalar(
        select(Meeting).where(Meeting.project_id == world.project.id, Meeting.number == number)
    )
    assert meeting is not None and meeting.media_attachment_id is not None
    attachment_id = meeting.media_attachment_id

    output = tmp_path / "media-out"
    output.mkdir()
    home = tmp_path / "worker"
    home.mkdir()
    before = _snapshot(upload_dir)
    worker = _start_worker(upload_dir / "meeting-media", home, output)
    try:
        admin = redis.Redis.from_url(_broker_url())
        try:
            assert await _wait_for(lambda: admin.exists(TOOLS_REPORT_KEY), 60), (home / "worker.log").read_text()
        finally:
            admin.close()
        task_id = str(uuid.uuid4())
        name = await claim_conversion(db_session, meeting.id, attachment_id, task_id, utcnow(), ceiling_seconds=600)
        assert name is not None
        await db_session.commit()
        convert_media_file.apply_async(args=[name], task_id=task_id)
        result = await _wait_for(lambda: take_result(task_id), 120)
        assert result, (home / "worker.log").read_text()
    finally:
        worker.terminate()
        worker.wait(timeout=30)

    log = (home / "worker.log").read_text()
    assert "NOPERM" not in log and "NoPermission" not in log, log
    assert result["status"] == "ok", result
    # The worker wrote only its task's directory in the output area; the recordings are as they were.
    assert [p.name for p in output.iterdir()] == [task_id]
    assert _snapshot(upload_dir) == before
    assert sorted(p.name for p in home.iterdir()) == ["worker.log"]

    outcome = await MeetingMediaService().finish_conversion(
        db_session, task_id, meeting.id, attachment_id, result, utcnow(), output_base=output
    )
    await db_session.commit()
    remove_output_dir(output, task_id)
    assert outcome.stored
    got = (await call(client, world, "member", "GET", f"{world.base}{number}/")).json()["media"]
    assert got["conversion_status"] == "ready" and got["content_type"] == "audio/ogg"
    assert list(output.iterdir()) == []
