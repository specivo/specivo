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
    assert _route("specivo.tasks.media.refresh_media_tools_report") == MEDIA_QUEUE
    default = celery_app.conf.task_default_queue
    for name in (
        "specivo.tasks.meetings.probe_meeting_media",
        "specivo.tasks.meetings.collect_meeting_media_probe",
        "specivo.tasks.meetings.sweep_media_probes",
    ):
        assert _route(name) == default, name


def test_the_sweep_runs_hourly() -> None:
    entry = celery_app.conf.beat_schedule["sweep-media-probes"]
    assert entry["task"] == "specivo.tasks.meetings.sweep_media_probes"
    from specivo.tasks.meetings import PROBE_SWEEP_INTERVAL_SECONDS

    assert entry["schedule"] == PROBE_SWEEP_INTERVAL_SECONDS
    report = celery_app.conf.beat_schedule["refresh-media-tools-report"]
    assert report["task"] == "specivo.tasks.media.refresh_media_tools_report"
    from specivo.tasks.media import REPORT_INTERVAL_SECONDS, REPORT_TTL_SECONDS

    assert report["schedule"] == REPORT_INTERVAL_SECONDS < REPORT_TTL_SECONDS


def _found(name: str | None):
    """A stand-in for ``run_async`` that answers *name* for the claim (and closes the coroutine)."""

    def run(coro: object) -> str | None:
        coro.close()  # type: ignore[attr-defined]
        return name

    return run


def test_the_probe_is_handed_over_and_its_result_collected_by_a_main_worker() -> None:
    """The media task has no callback: a default-queue task collects the result, so the media worker queues nothing."""
    from specivo.tasks import meetings

    name = "0f8fad5b-d9cb-469f-a165-70867728950e.mp3"
    with (
        patch("specivo.tasks.media.probe_media_file.apply_async") as send,
        patch.object(meetings.collect_meeting_media_probe, "apply_async") as collect,
        patch.object(meetings, "_media_worker_ready", return_value=True),
    ):
        with patch.object(meetings, "run_async", _found(None)):
            assert meetings.probe_meeting_media.run(7, 9) is False
        send.assert_not_called()
        with patch.object(meetings, "run_async", _found(name)):
            assert meetings.probe_meeting_media.run(7, 9) is True
    kwargs = send.call_args.kwargs
    assert kwargs["args"] == [name]
    assert "link" not in kwargs and "link_error" not in kwargs
    assert kwargs["expires"] > 0
    task_id = kwargs["task_id"]
    assert collect.call_args.kwargs["args"] == [task_id, 7, 9]
    assert collect.call_args.kwargs["countdown"] > 0


def test_nothing_is_queued_while_no_media_worker_has_reported() -> None:
    from specivo.tasks import meetings

    with (
        patch("specivo.tasks.media.probe_media_file.apply_async") as send,
        patch.object(meetings, "_media_worker_ready", return_value=False),
        patch.object(meetings, "run_async") as run,
    ):
        assert meetings.probe_meeting_media.run(7, 9) is False
    send.assert_not_called()
    run.assert_not_called()  # not even an attempt is counted


def test_the_media_worker_never_declares_its_queue() -> None:
    """Declaring would write the exchange's binding set; the main side does that when it publishes."""
    import subprocess
    import sys

    code = (
        "import specivo.tasks as t\n"
        "q = t.celery_app.conf.task_queues\n"
        "print(len(q), q[0].name, q[0].no_declare, t.celery_app.conf.broker_transport_options)\n"
    )
    env = {"PATH": os.environ["PATH"], "REDIS_URL": "redis://localhost:1/0", "SPECIVO_MEDIA_WORKER": "1"}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split()[:3] == ["1", MEDIA_QUEUE, "True"]
    assert "'ack_emulation': False" in done.stdout


def test_the_media_worker_stops_when_started_on_another_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo.tasks import media

    def consumer(*names: str) -> SimpleNamespace:
        return SimpleNamespace(task_consumer=SimpleNamespace(queues=[SimpleNamespace(name=n) for n in names]))

    exits: list[int] = []
    monkeypatch.setattr(media, "MEDIA_WORKER", True)
    monkeypatch.setattr(media.os, "_exit", exits.append)
    found = {"found": True, "version": "x", "path": "p"}
    monkeypatch.setattr(media, "leave_report", lambda: {"ffprobe": found, "ffmpeg": found})
    media._report_media_tools(consumer(MEDIA_QUEUE, "celery"))
    assert exits == [media._WRONG_QUEUE_EXIT]
    exits.clear()
    media._report_media_tools(consumer(MEDIA_QUEUE))
    assert exits == []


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
    merged: dict = {"services": {}, "networks": {}, "volumes": {}}
    for name in files:
        data = yaml.safe_load((ROOT / name).read_text())
        for service, spec in data["services"].items():
            merged["services"].setdefault(service, {}).update(spec)
        merged["networks"].update(data.get("networks") or {})
        merged["volumes"].update(data.get("volumes") or {})
    return merged


def test_the_media_worker_is_isolated() -> None:
    compose = _compose("docker-compose.yml")
    media = compose["services"]["celery-media"]
    command = media["command"]
    # The queue is fixed: MEDIA_QUEUE in .env must never point this worker at the default queue.
    assert "--queues=media" in command.split()
    assert {"--without-gossip", "--without-mingle", "--without-heartbeat"} <= set(command.split())
    # The task runs in PID 1 itself: a tool can neither kill nor stop it, and orphans are handed to it.
    assert "--pool=solo" in command.split()
    assert media["image"] == compose["services"]["celery-worker"]["image"]

    # No .env and no secrets: only the broker URL and its own settings.
    assert "env_file" not in media
    assert set(media["environment"]) == {
        "REDIS_URL",
        "SPECIVO_MEDIA_WORKER",
        "FFPROBE_PATH",
        "FFPROBE_TIMEOUT_SECONDS",
        "FFMPEG_PATH",
        "FFMPEG_TIMEOUT_SECONDS",
        "MEDIA_TOOL_MEMORY_MB",
        "MEDIA_OUTPUT_DIR",
    }
    assert media["environment"]["SPECIVO_MEDIA_WORKER"] == "1"
    # Its own Valkey user, never the main password.
    assert media["environment"]["REDIS_URL"].startswith(
        "${MEDIA_REDIS_URL:-redis://specivo-media:${MEDIA_VALKEY_PASSWORD"
    )
    assert "VALKEY_PASSWORD:" not in media["environment"]["REDIS_URL"].replace("MEDIA_VALKEY_PASSWORD", "")

    # Only the internal network that Valkey shares; nothing else is on it.
    assert media["networks"] == ["media"]
    assert compose["networks"]["media"] == {"internal": True}
    on_media = sorted(name for name, spec in compose["services"].items() if "media" in (spec.get("networks") or []))
    assert on_media == ["celery-media", "valkey"]
    assert "extra_hosts" not in media

    # The recordings only, read-only, and one writable place for converted files: the media-out
    # volume, a size-limited tmpfs; a read-only root; no capabilities; limits.
    assert media["volumes"] == [
        "${SPECIVO_DATA_DIR:-./specivo-data}/attachments/meeting-media:/app/data/attachments/meeting-media:ro",
        "media-out:/app/data/media-out",
    ]
    assert media["environment"]["MEDIA_OUTPUT_DIR"] == "/app/data/media-out"
    out = compose["volumes"]["media-out"]["driver_opts"]
    assert out["type"] == "tmpfs"
    assert out["o"].startswith("size=${MEDIA_OUTPUT_SIZE:-512m},uid=10001,gid=10001,mode=0700")
    assert {"noexec", "nosuid", "nodev"} <= set(out["o"].split(","))
    # Shared with the worker that checks and copies the files, and nobody else.
    sharing = sorted(
        name
        for name, spec in compose["services"].items()
        if any(str(v).startswith("media-out:") for v in spec.get("volumes") or [])
    )
    assert sharing == ["celery-media", "celery-worker"]
    assert media["read_only"] is True
    assert media["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in media["security_opt"]
    assert {"mem_limit", "cpus", "pids_limit"} <= set(media)
    assert "user" not in media  # the image's unprivileged user


def test_the_bundled_valkey_creates_the_media_user_with_the_rules_in_the_code() -> None:
    from specivo.core.media_tools import MEDIA_VALKEY_USER, media_acl_rules

    valkey = _compose("docker-compose.yml")["services"]["valkey"]
    script = valkey["command"][-1]
    line = f"printf 'user {MEDIA_VALKEY_USER} on >%s {media_acl_rules('media')}\\n' \"$$MEDIA_VALKEY_PASSWORD\""
    assert line in script
    assert "MEDIA_VALKEY_PASSWORD" in valkey["environment"]


def test_the_acl_rules_name_only_the_media_keys() -> None:
    from specivo.core.media_tools import media_acl_rules

    rules = media_acl_rules("media").split()
    assert rules[0] == "resetkeys"
    assert sorted(r for r in rules if r.startswith("~")) == ["~media", "~media:*"]
    assert not {"+sadd", "+srem", "+smembers"} & set(rules)  # the binding set is the main side's
    assert "resetchannels" in rules and not any(r.startswith("&") for r in rules)
    assert rules.index("-@all") < rules.index("+@connection") < rules.index("-@dangerous")
    assert not {"+@all", "+keys", "+scan", "+publish", "+eval", "+config"} & set(rules)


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
        "MEDIA_VALKEY_PASSWORD": "compose-config-check-media-password",
    }
    args = [arg for name in files for arg in ("-f", name)]
    done = subprocess.run(
        [str(_docker), "compose", *args, "config", "-q"], cwd=ROOT, env=env, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr


def test_results_expire_soon_after_the_collector_stops_looking() -> None:
    from specivo.core.media_tools import RESULT_TTL_SECONDS
    from specivo.tasks.meetings import COLLECT_FIRST_DELAY, COLLECT_MAX_DELAY, COLLECT_MAX_TRIES

    looked = sum(min(COLLECT_FIRST_DELAY * 2**n, COLLECT_MAX_DELAY) for n in range(COLLECT_MAX_TRIES))
    assert looked < RESULT_TTL_SECONDS <= 3600
