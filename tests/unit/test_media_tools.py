"""Running a native media tool with limits: argument list, clean environment, timeout, output cap, detection.

Uses small real executables written into a temporary directory (shell
scripts), not mocks: the point is what happens to a real child process.
"""

from __future__ import annotations

import os
import stat
import sys
import time
from pathlib import Path

import pytest

from specivo.core import media_tools
from specivo.core.media_tools import ToolLimits, detect_tool, resolve_tool, run_media_tool, tool_version

pytestmark = pytest.mark.unit

LIMITS = ToolLimits(timeout_seconds=5, memory_bytes=1024 * 1024 * 1024, max_output_bytes=65536)


@pytest.fixture
def unsandboxed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run tools without the sandbox, for tests whose leftovers must be able to write a marker.

    The sandbox would refuse that write and make a test of the clean-up pass whether or not
    anything was killed (the sandbox itself is tested in ``test_media_sandbox.py``).
    """
    monkeypatch.setattr(media_tools, "sandbox_plan", lambda: media_tools.SandboxPlan(sandboxed=False))


def script(directory: Path, name: str, body: str) -> Path:
    """An executable shell script *name* in *directory*."""
    path = directory / name
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_arguments_reach_the_tool_unchanged_without_a_shell(tmp_path: Path) -> None:
    echo = script(tmp_path, "echo-args", 'for a in "$@"; do printf "%s\\n" "$a"; done')
    tricky = ["-v", "--", "-starts with a dash.mp3", "a b; rm -rf /", "$(id)"]
    run = run_media_tool([str(echo), *tricky], LIMITS)
    assert run.returncode == 0
    assert run.stdout.decode().splitlines() == tricky


def test_the_tool_gets_a_clean_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", "never-to-be-seen-by-the-tool-0123456789")
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:secret@db/x")
    env = script(tmp_path, "show-env", "env")
    run = run_media_tool([str(env)], LIMITS)
    lines = set(run.stdout.decode().splitlines())
    assert not any(line.startswith(("SECRET_KEY=", "DATABASE_URL=", "REDIS_URL=")) for line in lines)
    assert "LC_ALL=C" in lines


def test_no_standard_input(tmp_path: Path) -> None:
    reader = script(tmp_path, "read-stdin", "cat; echo done")
    run = run_media_tool([str(reader)], LIMITS)
    assert run.stdout == b"done\n"


@pytest.mark.usefixtures("unsandboxed")
def test_a_tool_past_its_timeout_is_killed_with_its_children(tmp_path: Path) -> None:
    marker = tmp_path / "child-survived"
    sleeper = script(tmp_path, "sleeper", f"(sleep 3; touch {marker}) &\nsleep 30")
    started = time.monotonic()
    run = run_media_tool(
        [str(sleeper)], ToolLimits(timeout_seconds=0.5, memory_bytes=LIMITS.memory_bytes, max_output_bytes=1024)
    )
    assert run.timed_out
    assert run.returncode < 0
    assert time.monotonic() - started < 3
    time.sleep(3.5)
    assert not marker.exists(), "the tool's child kept running after the timeout"


def test_output_past_the_cap_stops_the_tool(tmp_path: Path) -> None:
    flood = script(tmp_path, "flood", "yes 0123456789")
    run = run_media_tool(
        [str(flood)], ToolLimits(timeout_seconds=10, memory_bytes=LIMITS.memory_bytes, max_output_bytes=4096)
    )
    assert run.output_limited
    assert not run.timed_out
    assert len(run.stdout) <= 4097


@pytest.mark.skipif(sys.platform != "linux", reason="RLIMIT_CPU is enforced the same way only on Linux")
def test_cpu_time_is_limited(tmp_path: Path) -> None:
    spin = script(tmp_path, "spin", "while :; do :; done")
    run = run_media_tool(
        [str(spin)],
        ToolLimits(timeout_seconds=20, memory_bytes=LIMITS.memory_bytes, max_output_bytes=1024, cpu_seconds=1),
    )
    assert not run.timed_out
    assert run.returncode < 0


def test_a_missing_binary_raises_oserror(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        run_media_tool([str(tmp_path / "missing")], LIMITS)


def test_resolve_prefers_the_configured_path(tmp_path: Path) -> None:
    tool = script(tmp_path, "ffprobe", "exit 0")
    assert resolve_tool("ffprobe", str(tool)) == str(tool)
    assert resolve_tool("ffprobe", str(tmp_path / "missing")) is None
    not_executable = tmp_path / "plain"
    not_executable.write_text("x")
    assert resolve_tool("ffprobe", str(not_executable)) is None


def test_version_is_read_from_the_first_line(tmp_path: Path) -> None:
    tool = script(tmp_path, "ffprobe", 'echo "ffprobe version 7.1.5-0+deb13u1 Copyright (c) 2007-2025"')
    assert tool_version(str(tool), "ffprobe") == "7.1.5-0+deb13u1"
    other = script(tmp_path, "other", 'echo "something else"')
    assert tool_version(str(other), "ffprobe") is None
    failing = script(tmp_path, "failing", "exit 3")
    assert tool_version(str(failing), "ffprobe") is None


def test_detection_with_a_missing_configured_binary(tmp_path: Path) -> None:
    info = detect_tool("ffprobe", str(tmp_path / "nope" / "ffprobe"))
    assert not info.found and info.path is None and info.version is None


def test_ffprobe_info_follows_the_environment_once_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = script(tmp_path, "ffprobe", 'echo "ffprobe version 9.9 Copyright"')
    monkeypatch.setenv("FFPROBE_PATH", str(tool))
    media_tools.reset_media_tools()
    try:
        info = media_tools.ffprobe_info()
        assert info.path == str(tool) and info.version == "9.9"
    finally:
        monkeypatch.delenv("FFPROBE_PATH")
        media_tools.reset_media_tools()


def test_settings_need_nothing_but_their_own_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("DATABASE_URL", "SECRET_KEY"):
        monkeypatch.delenv(name, raising=False)
    settings = media_tools.MediaToolSettings(_env_file=None)  # type: ignore[call-arg]
    assert settings.ffprobe_timeout_seconds == 30
    assert settings.ffprobe_path == ""
    assert os.path.normpath(settings.media_input_dir) == os.path.normpath("data/attachments/meeting-media")
    assert settings.media_allow_unisolated is False


def test_a_worker_report_that_does_not_read_is_no_report() -> None:
    from specivo.services.media_tools_status import parse_report

    for raw in (None, b"", b"not json", b"[]", b'{"ffprobe": 1}', b'{"reported_at": "x"}'):
        assert parse_report(raw) is None, raw
    status = parse_report(b'{"ffprobe": {"found": true, "version": "7.1"}, "reported_at": "2026-12-03T08:00:00+00:00"}')
    assert status is not None and status.ffprobe_found and status.ffprobe_version == "7.1"


@pytest.mark.skipif(sys.platform != "linux", reason="PR_SET_DUMPABLE is Linux only")
def test_the_worker_can_be_made_not_dumpable(tmp_path: Path) -> None:
    import subprocess

    code = "from specivo.core.media_tools import make_not_dumpable as m; import ctypes; print(m())"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert done.stdout.strip() == "True"


def test_not_dumpable_is_a_no_op_elsewhere() -> None:
    if sys.platform != "linux":
        assert media_tools.make_not_dumpable() is False


@pytest.mark.skipif(sys.platform != "linux", reason="needs /proc and PR_SET_CHILD_SUBREAPER")
@pytest.mark.usefixtures("unsandboxed")
def test_a_tool_that_escapes_its_process_group_is_killed_and_other_children_are_kept(tmp_path: Path) -> None:
    import subprocess

    marker = tmp_path / "escaped"
    escaper = script(tmp_path, "escaper", f"setsid sh -c 'sleep 2; touch {marker}' &\necho started")
    bystander = subprocess.Popen(["sleep", "30"])
    try:
        run = run_media_tool([str(escaper)], LIMITS)
        assert run.stdout == b"started\n"
        time.sleep(3)
        assert not marker.exists()  # the setsid() child did not outlive the run
        assert bystander.poll() is None  # a child that was there before is left alone
    finally:
        bystander.kill()
        bystander.wait()


@pytest.mark.skipif(sys.platform != "linux", reason="needs /proc and PR_SET_CHILD_SUBREAPER")
@pytest.mark.usefixtures("unsandboxed")
def test_a_forking_tool_that_ignores_sigterm_is_gone_within_the_deadline(tmp_path: Path) -> None:
    marker = tmp_path / "survived"
    # Grandchildren leave the group with setsid, ignore SIGTERM and keep forking for a while.
    body = (
        'spawn() { setsid sh -c \'trap "" TERM; i=0; while [ $i -lt 20 ]; do sleep 0.05 & i=$((i+1)); done; '
        f"sleep 3; touch {marker}' & }}\n"
        "spawn; spawn; spawn\necho started"
    )
    forker = script(tmp_path, "forker", body)
    # Processes that were there before the run are not the run's: once this process is a subreaper,
    # orphans of other tests in the same worker land here too (a detached `git maintenance` left
    # behind by `git commit`, as a zombie nobody reaps), and the run keeps them like any other.
    before = set(media_tools._descendants(os.getpid()))
    started = time.monotonic()
    run = run_media_tool([str(forker)], LIMITS)
    assert time.monotonic() - started < media_tools.LEFTOVER_DEADLINE_SECONDS + 2
    assert run.stdout == b"started\n"
    assert [key for key in media_tools._descendants(os.getpid()) if key not in before] == []
    time.sleep(4)
    assert not marker.exists()


def test_in_the_media_worker_no_tool_runs_unless_it_is_not_dumpable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "ran"
    tool = script(tmp_path, "tool", f"touch {marker}")
    monkeypatch.setattr(media_tools, "make_not_dumpable", lambda: False)
    monkeypatch.setattr(media_tools, "NOT_DUMPABLE_REQUIRED", True)
    monkeypatch.setenv("SPECIVO_MEDIA_WORKER", "1")
    with pytest.raises(media_tools.NotIsolatedError):
        run_media_tool([str(tool)], LIMITS)
    assert not marker.exists()
    assert tool_version(str(tool), "tool") is None  # detection fails closed too, without raising


def test_the_probe_is_unavailable_when_the_worker_cannot_protect_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from specivo.services.media_probe import probe_file

    fake = script(tmp_path, "ffprobe", "echo '{}'")
    monkeypatch.setenv("FFPROBE_PATH", str(fake))
    media_tools.reset_media_tools()
    monkeypatch.setattr(media_tools, "make_not_dumpable", lambda: False)
    monkeypatch.setattr(media_tools, "NOT_DUMPABLE_REQUIRED", True)
    monkeypatch.setenv("SPECIVO_MEDIA_WORKER", "1")
    try:
        result = probe_file(tmp_path / "any.mp3")
    finally:
        media_tools.reset_media_tools()
    assert result.status == "unavailable" and result.error == "not_isolated"


def test_the_media_worker_does_not_start_when_it_cannot_be_made_not_dumpable(tmp_path: Path) -> None:
    import subprocess

    code = (
        "import specivo.core.media_tools as m\n"
        "m.make_not_dumpable = lambda: False\n"
        "m.NOT_DUMPABLE_REQUIRED = True\n"
        "import specivo.tasks\n"
    )
    env = {**os.environ, "SPECIVO_MEDIA_WORKER": "1"}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, timeout=120, check=False)
    assert done.returncode != 0
    assert b"NotIsolatedError" in done.stderr


def test_outside_the_media_worker_a_failed_not_dumpable_does_not_stop_a_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(media_tools, "make_not_dumpable", lambda: False)
    monkeypatch.delenv("SPECIVO_MEDIA_WORKER", raising=False)
    assert run_media_tool([str(script(tmp_path, "ok", "echo ok"))], LIMITS).stdout == b"ok\n"


@pytest.mark.skipif(sys.platform != "linux", reason="needs PR_SET_DUMPABLE")
def test_a_tool_cannot_read_the_not_dumpable_worker_environment(tmp_path: Path) -> None:
    import subprocess

    # A worker that is not dumpable, holding a secret, runs a tool (same user) that reads its environ.
    code = (
        "import os, sys\n"
        "from specivo.core import media_tools as m\n"
        "from specivo.core.media_tools import ToolLimits, run_media_tool\n"
        "os.environ['SPECIVO_MEDIA_WORKER'] = '1'\n"
        # Without the sandbox, whose Landlock rules would refuse /proc anyway: this tests not-dumpable alone.
        "m.sandbox_plan = lambda: m.SandboxPlan(sandboxed=False)\n"
        "run = run_media_tool(['/bin/sh', '-c', f'cat /proc/{os.getpid()}/environ; echo rc=$?'],\n"
        "    ToolLimits(timeout_seconds=5, memory_bytes=1 << 30, max_output_bytes=65536))\n"
        "sys.stdout.buffer.write(run.stdout)\n"
    )
    env = {**os.environ, "REDIS_URL": "redis://specivo-media:never-to-be-read@valkey:6379/0"}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    assert b"never-to-be-read" not in done.stdout
    assert b"rc=0" not in done.stdout


def test_a_tools_report_that_is_oversized_nested_or_holds_free_text_is_cleaned() -> None:
    import json

    from specivo.services.media_tools_status import MAX_REPORT_BYTES, parse_report

    good = {"ffprobe": {"found": True, "version": "7.1.5-0+deb13u1"}, "reported_at": "2026-12-03T10:00:00+00:00"}
    assert parse_report(json.dumps(good)).ffprobe_version == "7.1.5-0+deb13u1"  # type: ignore[union-attr]
    padded = {**good, "pad": "x" * MAX_REPORT_BYTES}
    assert parse_report(json.dumps(padded)) is None
    assert parse_report("[" * 1500 + "]" * 1500) is None
    chatty = {**good, "ffprobe": {"found": True, "version": "7.1 and the notes of the board meeting"}}
    assert parse_report(json.dumps(chatty)).ffprobe_version is None  # type: ignore[union-attr]
