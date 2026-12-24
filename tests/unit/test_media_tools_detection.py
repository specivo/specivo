"""Detecting ffprobe: a success is kept, a failure is tried again after a pause, the hourly report re-detects.

A failed ``ffprobe -version`` at worker start must not make every later probe
``ffprobe_not_runnable`` until the worker restarts.
"""

from __future__ import annotations

import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from specivo.core import media_tools
from specivo.core.media_tools import FAILED_DETECTION_RETRY_SECONDS, ToolInfo
from specivo.schemas.media_probe import ProbeResult
from specivo.services import media_probe
from specivo.tasks import media

pytestmark = pytest.mark.unit

WORKING = 'echo "ffprobe version 9.9 Copyright"'
BROKEN = "exit 1"


class FakeClock:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeClock]:
    """A fresh detection on a hand-moved clock, without the sandbox (the scripts must run anywhere)."""
    fake = FakeClock()
    monkeypatch.delenv("FFPROBE_PATH", raising=False)
    monkeypatch.setattr(media_tools.FFPROBE_DETECTION, "clock", fake)
    unsandboxed = media_tools.SandboxPlan(sandboxed=False)
    monkeypatch.setattr(media_tools, "sandbox_plan", lambda: unsandboxed)
    monkeypatch.setattr(media_probe, "sandbox_plan", lambda: unsandboxed)
    media_tools.reset_media_tools()
    yield fake
    media_tools.reset_media_tools()


@pytest.fixture
def version_runs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The paths ``-version`` was run on, in order."""
    runs: list[str] = []
    real = media_tools.tool_version

    def counting(path: str, name: str) -> str | None:
        runs.append(path)
        return real(path, name)

    monkeypatch.setattr(media_tools, "tool_version", counting)
    return runs


def ffprobe_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    """Write (or rewrite) the ffprobe script used through FFPROBE_PATH."""
    path = tmp_path / "ffprobe"
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("FFPROBE_PATH", str(path))
    media_tools.get_media_tool_settings.cache_clear()
    return path


def test_a_failed_detection_is_tried_again_after_the_pause_and_probes_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, version_runs: list[str]
) -> None:
    ffprobe_script(tmp_path, monkeypatch, BROKEN)
    first = media_probe._ready_tool()
    assert isinstance(first, ProbeResult) and first.error == "ffprobe_not_runnable"

    path = ffprobe_script(tmp_path, monkeypatch, WORKING)
    clock.now += FAILED_DETECTION_RETRY_SECONDS
    assert media_probe._ready_tool() == (str(path), "9.9")
    assert len(version_runs) == 2


def test_within_the_pause_a_failure_is_not_detected_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, version_runs: list[str]
) -> None:
    ffprobe_script(tmp_path, monkeypatch, BROKEN)
    assert media_tools.ffprobe_info().version is None

    ffprobe_script(tmp_path, monkeypatch, WORKING)
    for _ in range(5):
        clock.now += (FAILED_DETECTION_RETRY_SECONDS - 1) / 5
        assert media_tools.ffprobe_info().version is None
    assert len(version_runs) == 1


def test_a_missing_ffprobe_is_looked_for_again_after_the_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    monkeypatch.setenv("FFPROBE_PATH", str(tmp_path / "ffprobe"))
    assert not media_tools.ffprobe_info().found

    path = ffprobe_script(tmp_path, monkeypatch, WORKING)
    assert not media_tools.ffprobe_info().found
    clock.now += FAILED_DETECTION_RETRY_SECONDS
    assert media_tools.ffprobe_info() == ToolInfo(name="ffprobe", path=str(path), version="9.9")


def test_a_success_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, version_runs: list[str]
) -> None:
    ffprobe_script(tmp_path, monkeypatch, WORKING)
    found = media_tools.ffprobe_info()
    assert found.version == "9.9"

    ffprobe_script(tmp_path, monkeypatch, BROKEN)
    clock.now += 10 * FAILED_DETECTION_RETRY_SECONDS
    assert media_tools.ffprobe_info() == found
    assert len(version_runs) == 1


def test_the_hourly_report_detects_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: FakeClock, version_runs: list[str]
) -> None:
    ffprobe_script(tmp_path, monkeypatch, WORKING)
    assert media.tools_report()["ffprobe"]["version"] == "9.9"

    ffprobe_script(tmp_path, monkeypatch, BROKEN)
    report = media.tools_report(redetect=True)
    assert report["ffprobe"] == {"found": True, "path": str(tmp_path / "ffprobe"), "version": None}
    # Probes now see the new state too, and it is a failure: tried again after the pause.
    assert media_tools.ffprobe_info().version is None
    assert len(version_runs) == 2


def test_the_hourly_task_asks_for_a_new_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(media, "leave_report", lambda **kwargs: calls.append(kwargs) or {})
    media.refresh_media_tools_report()
    assert calls == [{"redetect": True}]
