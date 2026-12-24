"""The sandbox of a media tool: prlimit, Landlock and seccomp, and that a run fails closed without them.

The first part runs everywhere: the command line, and the refusals when
``prlimit`` is missing or the launcher cannot apply the sandbox (a fake
``prlimit`` and a launcher whose checks fail show the tool never starts).

The second part needs a Linux kernel with Landlock and libseccomp (CI and the
media image); it is skipped elsewhere with the reason. It runs a small Python
program as the "tool" inside the real sandbox and checks what it may not do.
"""

from __future__ import annotations

import os
import shutil
import stat
import struct
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from specivo.core import media_sandbox, media_tools
from specivo.core.media_tools import (
    SandboxPlan,
    SandboxUnavailableError,
    ToolLimits,
    run_media_tool,
    sandbox_command,
)
from specivo.services.media_probe import probe_file
from tests.fixtures.media_samples import make, media_dir, needs_ffmpeg  # noqa: F401

pytestmark = pytest.mark.unit

LIMITS = ToolLimits(timeout_seconds=5, memory_bytes=1024 * 1024 * 1024, max_output_bytes=65536)

#: Why the sandbox cannot be tested here (None: it can).
SANDBOX_PROBLEM = media_tools.sandbox_problem()
#: A system Python the sandbox lets run (its standard library is under /usr); a Python elsewhere could not.
SYSTEM_PYTHON = shutil.which("python3", path="/usr/local/bin:/usr/bin")

#: CI sets SPECIVO_REQUIRE_SANDBOX: there these tests fail rather than skip when the runner lacks the sandbox.
needs_sandbox = pytest.mark.skipif(
    (SANDBOX_PROBLEM is not None or SYSTEM_PYTHON is None) and os.environ.get("SPECIVO_REQUIRE_SANDBOX") != "1",
    reason=f"needs Linux with Landlock, libseccomp and prlimit, and a system python3 (here: {SANDBOX_PROBLEM})",
)


@pytest.fixture(autouse=True)
def fresh_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("FFPROBE_PATH", raising=False)
    media_tools.reset_media_tools()
    yield
    media_tools.reset_media_tools()


def script(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def refuse_unsandboxed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEDIA_ALLOW_UNSANDBOXED", "false")
    media_tools.reset_media_tools()


# ---------------------------------------------------------------------------
# The command line, and failing closed (every platform)
# ---------------------------------------------------------------------------


def test_the_command_runs_the_tool_under_prlimit_with_every_limit_then_the_launcher() -> None:
    limits = ToolLimits(timeout_seconds=30, memory_bytes=256 * 1024 * 1024, max_output_bytes=4096, max_open_files=32)
    command = sandbox_command(
        ["/usr/bin/ffprobe", "-v", "error"], limits, 9, SandboxPlan(sandboxed=True, prlimit="/usr/bin/prlimit")
    )
    end = command.index("--")
    assert command[0] == "/usr/bin/prlimit"
    options = dict(part.split("=", 1) for part in command[1:end])
    assert set(options) == {"--as", "--cpu", "--fsize", "--nofile", "--core"}
    assert int(options["--as"]) <= 256 * 1024 * 1024
    assert int(options["--cpu"]) <= 31
    assert int(options["--fsize"]) <= 4096
    assert int(options["--nofile"]) <= 32
    assert options["--core"] == "0"
    # Then the launcher, isolated from the environment and site packages, then the tool after its own "--".
    launcher = command[end + 1 :]
    assert launcher[:5] == [sys.executable, "-I", "-S", "-B", media_sandbox.__file__]
    assert launcher[6:] == ["--", "/usr/bin/ffprobe", "-v", "error"]
    import json

    spec = json.loads(launcher[5])
    assert spec["sandbox"] is True and spec["status_fd"] == 9 and spec["executables"] == ["/usr/bin/ffprobe"]
    assert set(spec["limits"]) == set(media_sandbox.LIMIT_NAMES)


def test_without_prlimit_nothing_runs_and_the_probe_is_sandbox_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refuse_unsandboxed(monkeypatch)
    monkeypatch.setattr(media_tools, "PRLIMIT_SEARCH_PATH", str(tmp_path / "nowhere"))
    marker = tmp_path / "ran"
    tool = script(tmp_path, "tool", f"touch {marker}")
    with pytest.raises(SandboxUnavailableError, match="no_prlimit"):
        run_media_tool([str(tool)], LIMITS)
    assert not marker.exists()
    # Detection fails closed without raising, and a probe says why.
    assert media_tools.tool_version(str(tool), "tool") is None
    monkeypatch.setenv("FFPROBE_PATH", str(tool))
    media_tools.reset_media_tools()
    recording = tmp_path / "rec.mp3"
    recording.write_bytes(b"x")
    result = probe_file(recording)
    assert (result.status, result.error) == ("unavailable", "sandbox_unavailable")
    assert not marker.exists()


def test_a_host_without_the_sandbox_refuses_unless_explicitly_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(media_tools, "sandbox_problem", lambda: "no_landlock")
    tool = script(tmp_path, "tool", "echo ran")
    refuse_unsandboxed(monkeypatch)
    with pytest.raises(SandboxUnavailableError, match="no_landlock"):
        run_media_tool([str(tool)], LIMITS)
    monkeypatch.setenv("MEDIA_ALLOW_UNSANDBOXED", "true")
    media_tools.reset_media_tools()
    assert run_media_tool([str(tool)], LIMITS).stdout == b"ran\n"


def test_the_setting_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MEDIA_ALLOW_UNSANDBOXED", raising=False)
    assert media_tools.MediaToolSettings(_env_file=None).media_allow_unsandboxed is False  # type: ignore[call-arg]


def test_a_prlimit_that_does_not_start_the_launcher_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``prlimit`` failing (a limit above the hard one, say) exits without the launcher's report."""
    refuse_unsandboxed(monkeypatch)
    script(tmp_path, "prlimit", "echo 'prlimit: failed to set the AS resource limit' >&2; exit 1")
    monkeypatch.setattr(media_tools, "PRLIMIT_SEARCH_PATH", str(tmp_path))
    monkeypatch.setattr(media_sandbox, "sandbox_problem", lambda: None)
    marker = tmp_path / "ran"
    with pytest.raises(SandboxUnavailableError, match="no_report"):
        run_media_tool([str(script(tmp_path, "tool", f"touch {marker}"))], LIMITS)
    assert not marker.exists()


def test_a_launcher_that_cannot_apply_the_sandbox_never_starts_the_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A ``prlimit`` that skips the limits: the launcher's own check refuses, before any exec."""
    refuse_unsandboxed(monkeypatch)
    script(tmp_path, "prlimit", 'while [ "$1" != "--" ]; do shift; done; shift; exec "$@"')
    monkeypatch.setattr(media_tools, "PRLIMIT_SEARCH_PATH", str(tmp_path))
    monkeypatch.setattr(media_sandbox, "sandbox_problem", lambda: None)
    marker = tmp_path / "ran"
    with pytest.raises(SandboxUnavailableError, match="limits"):
        run_media_tool([str(script(tmp_path, "tool", f"touch {marker}"))], LIMITS)
    assert not marker.exists()
    assert "sandbox could not be applied (limits)" in caplog.text


def test_the_launcher_refuses_a_sandbox_spec_without_every_limit() -> None:
    with pytest.raises(media_sandbox.SandboxError, match="limits"):
        media_sandbox._prepare({"sandbox": True, "limits": {"RLIMIT_AS": 1 << 30}})


@pytest.mark.skipif(sys.platform == "linux", reason="checks the answer of a host without Landlock")
def test_a_host_without_landlock_says_so() -> None:
    assert media_sandbox.sandbox_problem() == "not_linux"
    with pytest.raises(media_sandbox.SandboxError, match="no_landlock"):
        media_sandbox.apply_landlock([])


# ---------------------------------------------------------------------------
# The real sandbox (Linux with Landlock and libseccomp)
# ---------------------------------------------------------------------------


def run_python(code: str, tmp_path: Path) -> str:
    """Run *code* in a system Python as the sandboxed tool; its standard output."""
    assert SYSTEM_PYTHON is not None
    run = run_media_tool([SYSTEM_PYTHON, "-I", "-S", "-B", "-c", code], LIMITS)
    assert run.returncode == 0, run.stderr
    return run.stdout.decode()


def attempt(label: str, statement: str) -> str:
    """Python lines that run *statement* and print ``label ok`` or ``label errno <n>``."""
    return (
        f"try:\n    {statement}\n    print('{label} ok')\n"
        f"except OSError as exc:\n    print('{label} errno', exc.errno)\n"
    )


@needs_sandbox
def test_sockets_are_refused(tmp_path: Path) -> None:
    code = "import socket\n" + "".join(
        (
            attempt("inet", "socket.socket(socket.AF_INET, socket.SOCK_STREAM)"),
            attempt("unix", "socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)"),
            attempt("pair", "socket.socketpair()"),
        )
    )
    assert run_python(code, tmp_path).splitlines() == ["inet errno 1", "unix errno 1", "pair errno 1"]


@needs_sandbox
def test_ptrace_and_reading_another_process_memory_are_refused(tmp_path: Path) -> None:
    code = (
        "import ctypes, os\n"
        "libc = ctypes.CDLL(None, use_errno=True)\n"
        "print('ptrace', libc.ptrace(16, os.getppid() or 1, None, None), ctypes.get_errno())\n"  # PTRACE_ATTACH
        "buf = ctypes.create_string_buffer(8)\n"
        "class V(ctypes.Structure):\n"
        "    _fields_ = [('base', ctypes.c_void_p), ('len', ctypes.c_size_t)]\n"
        "local, remote = V(ctypes.addressof(buf), 8), V(ctypes.addressof(buf), 8)\n"
        "n = libc.process_vm_readv(os.getpid(), ctypes.byref(local), 1, ctypes.byref(remote), 1, 0)\n"
        "print('vm_readv', n, ctypes.get_errno())\n"
    )
    assert run_python(code, tmp_path).splitlines() == ["ptrace -1 1", "vm_readv -1 1"]


@needs_sandbox
def test_no_file_can_be_written_created_or_removed(tmp_path: Path) -> None:
    existing = tmp_path / "existing"
    existing.write_text("keep")
    code = "import os\n" + "".join(
        (
            attempt("create", f"open({str(tmp_path / 'new')!r}, 'w')"),
            attempt("append", f"open({str(existing)!r}, 'a')"),
            attempt("devnull", "open('/dev/null', 'w')"),
            attempt("unlink", f"os.unlink({str(existing)!r})"),
            attempt("mkdir", f"os.mkdir({str(tmp_path / 'dir')!r})"),
            attempt("rename", f"os.rename({str(existing)!r}, {str(tmp_path / 'moved')!r})"),
        )
    )
    lines = run_python(code, tmp_path).splitlines()
    assert [line.split()[1] for line in lines] == ["errno"] * 6, lines
    assert existing.read_text() == "keep" and not (tmp_path / "new").exists()


@needs_sandbox
def test_no_file_size_mode_times_or_attributes_can_be_changed(tmp_path: Path) -> None:
    """Landlock does not cover these: seccomp refuses them, even on a file the tool could read."""
    existing = tmp_path / "existing"
    existing.write_text("keep")
    existing.chmod(0o644)
    before = existing.stat()
    target = str(existing)
    code = "import os\n" + "".join(
        (
            attempt("truncate", f"os.truncate({target!r}, 0)"),
            attempt("chmod", f"os.chmod({target!r}, 0o777)"),
            attempt("utime", f"os.utime({target!r}, (0, 0))"),
            attempt("setxattr", f"os.setxattr({target!r}, 'user.note', b'x')"),
            attempt("ftruncate", "os.ftruncate(1, 0)"),
            attempt("memfd", "os.memfd_create('x')"),
            attempt("unshare", "os.unshare(os.CLONE_NEWUSER)"),
        )
    )
    assert run_python(code, tmp_path).splitlines() == [
        "truncate errno 1",
        "chmod errno 1",
        "utime errno 1",
        "setxattr errno 1",
        "ftruncate errno 1",
        "memfd errno 1",
        "unshare errno 1",
    ]
    after = existing.stat()
    assert existing.read_text() == "keep"
    assert (after.st_mode, after.st_mtime_ns) == (before.st_mode, before.st_mtime_ns)


@needs_sandbox
def test_signals_reach_only_the_tool_itself(tmp_path: Path) -> None:
    """The worker (PID 1 of its container) handles SIGTERM: the tool must not be able to send it."""
    code = "import os, signal\n" + "".join(
        (
            attempt("self", "os.kill(os.getpid(), 0)"),
            attempt("parent", "os.kill(os.getppid(), 0)"),
            attempt("init", "os.kill(1, 0)"),
            attempt("group", "os.kill(0, 0)"),
            attempt("everyone", "os.kill(-1, 0)"),
        )
    )
    assert run_python(code, tmp_path).splitlines() == [
        "self ok",
        "parent errno 1",
        "init errno 1",
        "group errno 1",
        "everyone errno 1",
    ]


@needs_sandbox
def test_no_signal_owner_and_no_change_to_another_process(tmp_path: Path) -> None:
    """fcntl's signal owner, limits, scheduling and priority: only of the tool itself."""
    code = "import fcntl, os, resource\n" + "".join(
        (
            attempt("setown", "fcntl.fcntl(1, fcntl.F_SETOWN, os.getppid())"),
            attempt("setsig", "fcntl.fcntl(1, 10, 9)"),  # F_SETSIG
            attempt("prlimit_parent", "resource.prlimit(os.getppid(), resource.RLIMIT_NOFILE)"),
            attempt("prlimit_self", "resource.prlimit(0, resource.RLIMIT_NOFILE)"),
            attempt("affinity", "os.sched_setaffinity(os.getppid(), {0})"),
            attempt("priority", "os.setpriority(os.PRIO_PROCESS, os.getppid(), 19)"),
            attempt("pidfd", "os.pidfd_open(os.getppid())"),
        )
    )
    assert run_python(code, tmp_path).splitlines() == [
        "setown errno 1",
        "setsig errno 1",
        "prlimit_parent errno 1",
        "prlimit_self ok",
        "affinity errno 1",
        "priority errno 1",
        "pidfd errno 1",
    ]


@needs_sandbox
def test_priorities_cannot_be_set_for_any_process_user_or_group(tmp_path: Path) -> None:
    """The worker runs under the same uid: PRIO_USER or a process group with 0 would reach it."""
    code = (
        "import ctypes, os, platform\n"
        "libc = ctypes.CDLL(None, use_errno=True)\n"
        "ioprio_set = {'x86_64': 251, 'aarch64': 30}[platform.machine()]\n"
        + "".join(
            (
                attempt("user", "os.setpriority(os.PRIO_USER, 0, 19)"),
                attempt("group", "os.setpriority(os.PRIO_PGRP, 0, 19)"),
                attempt("process", "os.setpriority(os.PRIO_PROCESS, 0, 19)"),
            )
        )
        + "for label, which in (('io_process', 1), ('io_group', 2), ('io_user', 3)):\n"
        "    ctypes.set_errno(0)\n"
        "    result = libc.syscall(ioprio_set, which, 0, (3 << 13) | 7)\n"  # IOPRIO_CLASS_IDLE
        "    print(label, result, ctypes.get_errno())\n"
    )
    assert run_python(code, tmp_path).splitlines() == [
        "user errno 1",
        "group errno 1",
        "process errno 1",
        "io_process -1 1",
        "io_group -1 1",
        "io_user -1 1",
    ]


@needs_sandbox
def test_newer_calls_are_refused_by_number_and_unreviewed_ones_do_not_exist(tmp_path: Path) -> None:
    """Raw numbers, as a libseccomp that does not know the names would leave them."""
    code = (
        "import ctypes\n"
        "libc = ctypes.CDLL(None, use_errno=True)\n"
        "for number in (434, 435, 437, 440, 452, 463, 466, 467, 500, 599):\n"
        "    ctypes.set_errno(0)\n"
        "    result = libc.syscall(number, -1, 0, 0, 0, 0)\n"
        "    print(number, result, ctypes.get_errno())\n"
    )
    assert run_python(code, tmp_path).splitlines() == [
        "434 -1 1",  # pidfd_open
        "435 -1 38",  # clone3: ENOSYS, libc falls back to clone
        "437 -1 38",  # openat2: ENOSYS, libc falls back to openat
        "440 -1 1",  # process_madvise
        "452 -1 1",  # fchmodat2
        "463 -1 1",  # setxattrat
        "466 -1 1",  # removexattrat
        "467 -1 38",  # newer than the reviewed calls
        "500 -1 38",
        "599 -1 38",
    ]


@needs_sandbox
def test_only_system_files_can_be_read_by_path(tmp_path: Path) -> None:
    other = tmp_path / "other-meeting.mp3"
    other.write_bytes(b"secret recording")
    code = "".join(
        (
            attempt("library", "open('/etc/ld.so.cache', 'rb').read(1)"),
            attempt("recording", f"open({str(other)!r}, 'rb').read()"),
            attempt("proc", "open('/proc/1/environ', 'rb').read()"),
            attempt("listing", f"__import__('os').listdir({str(tmp_path)!r})"),
        )
    )
    assert run_python(code, tmp_path).splitlines() == [
        "library ok",
        "recording errno 13",
        "proc errno 13",
        "listing errno 13",
    ]


@needs_sandbox
def test_the_tool_inherits_no_descriptor_but_its_standard_ones(tmp_path: Path) -> None:
    """Not the launcher's status pipe, nor anything of the worker's."""
    code = (
        "import os\n"
        "def is_open(fd):\n"
        "    try:\n"
        "        os.fstat(fd)\n"
        "        return True\n"
        "    except OSError:\n"
        "        return False\n"
        "print(' '.join(str(fd) for fd in range(3, 256) if is_open(fd)) or 'none')\n"
    )
    assert run_python(code, tmp_path).strip() == "none"


# ---------------------------------------------------------------------------
# ffprobe through the descriptor (sandboxed on Linux; elsewhere with the test opt-out)
# ---------------------------------------------------------------------------


def _top_level_atoms(path: Path) -> list[str]:
    atoms: list[str] = []
    data = path.read_bytes()
    offset = 0
    while offset + 8 <= len(data):
        size, kind = struct.unpack(">I4s", data[offset : offset + 8])
        atoms.append(kind.decode("latin-1"))
        if size < 8:
            break
        offset += size
    return atoms


@needs_ffmpeg
def test_an_mp4_with_its_index_at_the_end_is_probed_through_the_descriptor(
    media_dir: Path,  # noqa: F811
    tmp_path: Path,
) -> None:
    clip = make(media_dir, "h264")
    atoms = _top_level_atoms(clip)
    assert atoms.index("mdat") < atoms.index("moov"), atoms  # ffmpeg's default: the index last
    target = tmp_path / "rec.mp4"
    shutil.copy(clip, target)
    result = probe_file(target)
    assert result.status == "ok", result.error
    assert result.probe is not None and result.probe.container == "mp4"
    assert {(s.type, s.codec) for s in result.probe.streams} == {("video", "h264"), ("audio", "aac")}
    assert result.duration_ms is not None and result.duration_ms > 500


@needs_ffmpeg
@needs_sandbox
def test_ffprobe_runs_sandboxed_for_real(media_dir: Path, tmp_path: Path) -> None:  # noqa: F811
    for name in ("mp3", "m4a", "opus", "wav", "vp9"):
        result = probe_file(make(media_dir, name))
        assert result.status == "ok", (name, result.error)
