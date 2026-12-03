"""The media tools run on their own queue, in an isolated worker; the image ships ffmpeg.

ffprobe parses untrusted uploads, so the Compose service that runs it must
hold no secrets and reach nothing but Valkey. These tests read the Compose
files and the Dockerfile as written; ``docker compose config`` checks them
when Docker is installed.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from specivo.tasks import MEDIA_QUEUE, celery_app
from specivo.tasks.media import _consumes_media_queue

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]


def _route(task_name: str) -> str:
    return celery_app.amqp.router.route({}, task_name, args=(), kwargs={})["queue"].name


def test_only_the_tool_task_goes_to_the_media_queue() -> None:
    assert MEDIA_QUEUE == "media"
    assert _route("specivo.tasks.media.probe_media_file") == MEDIA_QUEUE
    default = celery_app.conf.task_default_queue
    for name in (
        "specivo.tasks.meetings.probe_meeting_media",
        "specivo.tasks.meetings.store_meeting_media_probe",
        "specivo.tasks.meetings.sweep_media_probes",
    ):
        assert _route(name) == default, name


def test_the_sweep_runs_hourly() -> None:
    entry = celery_app.conf.beat_schedule["sweep-media-probes"]
    assert entry["task"] == "specivo.tasks.meetings.sweep_media_probes"
    from specivo.tasks.meetings import PROBE_SWEEP_INTERVAL_SECONDS

    assert entry["schedule"] == PROBE_SWEEP_INTERVAL_SECONDS


def _found(name: str | None):
    """A stand-in for ``run_async`` that answers *name* for the file lookup (and closes the coroutine)."""

    def run(coro: object) -> str | None:
        coro.close()  # type: ignore[attr-defined]
        return name

    return run


def test_the_probe_is_handed_to_the_media_worker_with_the_store_task_linked() -> None:
    from specivo.tasks import meetings

    name = "0f8fad5b-d9cb-469f-a165-70867728950e.mp3"
    with patch("specivo.tasks.media.probe_media_file.apply_async") as send:
        with patch.object(meetings, "run_async", _found(None)):
            assert meetings.probe_meeting_media.run(7, 9) is False
        send.assert_not_called()
        with patch.object(meetings, "run_async", _found(name)):
            assert meetings.probe_meeting_media.run(7, 9) is True
    kwargs = send.call_args.kwargs
    assert kwargs["args"] == [name]
    link = kwargs["link"]
    assert link.task == "specivo.tasks.meetings.store_meeting_media_probe"
    assert tuple(link.args) == (7, 9)
    assert kwargs["expires"] > 0


def test_only_the_media_worker_reports_its_tools() -> None:
    def consumer(*names: str) -> SimpleNamespace:
        return SimpleNamespace(task_consumer=SimpleNamespace(queues=[SimpleNamespace(name=n) for n in names]))

    assert _consumes_media_queue(consumer(MEDIA_QUEUE)) is True
    assert _consumes_media_queue(consumer("celery")) is False
    assert _consumes_media_queue(object()) is False


# ---------------------------------------------------------------------------
# Compose and image
# ---------------------------------------------------------------------------


def _compose(*files: str) -> dict:
    merged: dict = {"services": {}, "networks": {}}
    for name in files:
        data = yaml.safe_load((ROOT / name).read_text())
        for service, spec in data["services"].items():
            merged["services"].setdefault(service, {}).update(spec)
        merged["networks"].update(data.get("networks") or {})
    return merged


def test_the_media_worker_is_isolated() -> None:
    compose = _compose("docker-compose.yml")
    media = compose["services"]["celery-media"]
    command = media["command"]
    assert "--queues=${MEDIA_QUEUE:-media}" in command
    assert media["image"] == compose["services"]["celery-worker"]["image"]

    # No .env and no secrets: only the broker URL and its own settings.
    assert "env_file" not in media
    assert set(media["environment"]) == {
        "REDIS_URL",
        "SPECIVO_MEDIA_WORKER",
        "MEDIA_QUEUE",
        "FFPROBE_PATH",
        "FFPROBE_TIMEOUT_SECONDS",
        "MEDIA_TOOL_MEMORY_MB",
    }
    assert media["environment"]["SPECIVO_MEDIA_WORKER"] == "1"

    # Only the internal network that Valkey shares; nothing else is on it.
    assert media["networks"] == ["media"]
    assert compose["networks"]["media"] == {"internal": True}
    on_media = sorted(name for name, spec in compose["services"].items() if "media" in (spec.get("networks") or []))
    assert on_media == ["celery-media", "valkey"]
    assert "extra_hosts" not in media

    # The attachments only, read-only; a read-only root; no capabilities; limits.
    assert media["volumes"] == ["${SPECIVO_DATA_DIR:-./specivo-data}/attachments:/app/data/attachments:ro"]
    assert media["read_only"] is True
    assert media["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in media["security_opt"]
    assert {"mem_limit", "cpus", "pids_limit"} <= set(media)
    assert "user" not in media  # the image's unprivileged user


def test_the_general_workers_do_not_take_the_media_queue() -> None:
    services = _compose("docker-compose.yml")["services"]
    assert "--queues" not in services["celery-worker"]["command"]
    assert "media" not in services["celery-embeddings"]["command"].replace("celery-media", "")


def test_the_dev_overlay_keeps_the_media_worker_isolated() -> None:
    services = _compose("docker-compose.yml", "docker-compose.dev.yml")["services"]
    media = services["celery-media"]
    assert media["image"] == "specivo/specivo:dev"
    assert set(media["environment"]) == {"REDIS_URL", "PYTHONPATH"}
    assert all(volume.endswith(":ro") for volume in media["volumes"])


def test_the_image_installs_ffmpeg_in_the_patched_apt_layer() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    layer = re.search(r"RUN apt-get update -qq && apt-get upgrade -y -qq(.*?)\n\n", dockerfile, re.S)
    assert layer is not None
    assert "apt-get install -y -qq --no-install-recommends ffmpeg" in layer.group(1)


_docker = shutil.which("docker")


@pytest.mark.skipif(_docker is None, reason="docker is not installed")
@pytest.mark.parametrize("files", [("docker-compose.yml",), ("docker-compose.yml", "docker-compose.dev.yml")])
def test_compose_config_is_valid(files: tuple[str, ...]) -> None:
    env = {
        **{k: v for k, v in os.environ.items() if k not in ("COMPOSE_PROJECT_NAME", "COMPOSE_FILE")},
        "SECRET_KEY": "compose-config-check-key-0123456789abcdef",
        "POSTGRES_PASSWORD": "compose-config-check-password",
        "VALKEY_PASSWORD": "compose-config-check-password",
    }
    args = [arg for name in files for arg in ("-f", name)]
    done = subprocess.run(
        [str(_docker), "compose", *args, "config", "-q"], cwd=ROOT, env=env, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
