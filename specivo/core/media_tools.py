"""Run a native media tool (ffprobe, ffmpeg) on an untrusted file, with limits.

Media tools parse files people uploaded, so a crafted file may exploit a bug
in a decoder. Every run goes through :func:`run_media_tool`, which gives the
tool as little as possible:

* an argument list, never a shell; the caller puts ``--`` before the path;
* a clean environment (a fixed ``PATH`` and ``LC_ALL=C`` only): no secrets
  of the worker reach the tool, which is started by its full path;
* no standard input, and every other file descriptor closed;
* its own process group, killed whole on the wall-clock timeout;
* resource limits set in the child before ``exec``: CPU seconds, address
  space, the size of any file it writes (its standard output and error go to
  files, so the same limit caps them), open files, and no core dumps; of its
  standard output and error no more than ``max_capture_bytes`` is read back;
* the worker's own unprivileged user (the image runs as uid 10001).

The isolation around the process is the deployment's: the bundled Compose
file runs these tasks in the ``celery-media`` service only, on a queue of
their own (``MEDIA_QUEUE``), on a network that reaches Valkey and nothing
else, without the database URL or the secret key, with the attachments
mounted read-only, one writable directory of bounded size for converted
files (``MEDIA_OUTPUT_DIR``), a read-only root file system, no capabilities and CPU,
memory and process limits (see ``docker-compose.yml``).

Settings come from :class:`MediaToolSettings`, which reads only its own
variables: the media worker runs without the database URL and secret key that
the main :class:`~specivo.core.config.Settings` requires.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

#: Environment given to a media tool: nothing of the worker's own (it is started by its full path).
TOOL_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
#: Prefix of every Valkey key the media worker may write besides its queue (results, the tool report).
MEDIA_KEY_PREFIX = "media:"
#: Valkey key holding the media worker's tool report (JSON), written at its start (``specivo.tasks.media``).
TOOLS_REPORT_KEY = f"{MEDIA_KEY_PREFIX}tools-report"
#: Valkey key of one media task's result (JSON), read and deleted by the task that collects it.
RESULT_KEY = MEDIA_KEY_PREFIX + "result:{task_id}"
#: How long an uncollected result stays in Valkey: a little longer than the collecting task looks
#: for it (about 40 minutes, ``specivo.tasks.meetings.COLLECT_*``), so nothing lingers.
RESULT_TTL_SECONDS = 3600
#: The Valkey user of the isolated media worker (an ACL user; see :func:`media_acl_rules`).
MEDIA_VALKEY_USER = "specivo-media"
#: The commands that user may run: Celery's consumer on a Redis list without acknowledgement
#: emulation, remote control or queue declaration (``BRPOP``, ``LPUSH`` to requeue), and its own
#: result and report keys. Keys and channels are limited by :func:`media_acl_rules`. No set
#: commands: the exchange bindings are the main side's (it declares the queue when it publishes).
MEDIA_ACL_COMMANDS = (
    "-@all +@connection -@dangerous +brpop +lpush +rpush +llen +get +set +setex +getdel +del +exists +expire"
)
#: How long ``<tool> -version`` may take.
VERSION_TIMEOUT_SECONDS = 10
#: The longest version string kept.
VERSION_MAX = 80


class MediaToolSettings(BaseSettings):
    """The media tool settings; the media worker reads these without the main settings."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    #: The ffprobe binary; empty looks for ``ffprobe`` on ``PATH``.
    ffprobe_path: str = ""
    #: Wall-clock limit of one probe; the process group is killed after it.
    ffprobe_timeout_seconds: int = Field(default=30, ge=1, le=600)
    #: Address space a media tool may use, in MiB.
    media_tool_memory_mb: int = Field(default=1024, ge=64, le=65536)
    #: Where the recordings are: the ``meeting-media`` subdirectory of ``Settings.attachment_upload_dir``
    #: (the only one the isolated media worker gets, read-only).
    media_input_dir: str = "data/attachments/meeting-media"
    #: The ffmpeg binary; empty looks for ``ffmpeg`` on ``PATH``.
    ffmpeg_path: str = ""
    #: The longest one conversion may take, whatever the recording's length (each run's own limit
    #: is scaled to the duration, ``specivo.services.media_convert.conversion_timeout``).
    ffmpeg_timeout_seconds: int = Field(default=1800, ge=1, le=6 * 3600)
    #: Where the media worker writes converted files, one directory per task, for the main side to
    #: check and copy into place (the only directory the isolated media worker may write).
    media_output_dir: str = "data/media-out"
    #: Run media tools in a worker that is not the isolated one (``MEDIA_QUEUE=celery``, installs
    #: without Compose). Off: such a worker refuses, and the metadata is ``unavailable: not_isolated``.
    media_allow_unisolated: bool = False


def media_acl_rules(queue: str) -> str:
    """The ACL rules of :data:`MEDIA_VALKEY_USER` for the media *queue*: that list and ``media:*`` keys.

    No other key and no channel: the user cannot read sessions, tokens or rate
    limits, nor push to another queue (which a main worker would run). The
    bundled Valkey writes the same rules (``docker-compose.yml``; a test
    compares them).
    """
    keys = f"~{queue} ~{MEDIA_KEY_PREFIX}*"
    return f"resetkeys {keys} resetchannels {MEDIA_ACL_COMMANDS}"


@lru_cache
def get_media_tool_settings() -> MediaToolSettings:
    return MediaToolSettings()


@dataclass(frozen=True)
class ToolLimits:
    """Limits of one run of a media tool."""

    timeout_seconds: float
    memory_bytes: int
    #: The most a run may write to a file, its output included; past it the tool gets ``SIGXFSZ``.
    max_output_bytes: int
    #: CPU seconds; defaults to the wall-clock timeout plus one.
    cpu_seconds: int | None = None
    max_open_files: int = 64
    #: The most of the standard output and error read back; defaults to ``max_output_bytes``.
    #: A tool that writes a large file (ffmpeg) gets a small cap here for its messages.
    max_capture_bytes: int | None = None

    @property
    def capture_bytes(self) -> int:
        return min(self.max_output_bytes, self.max_capture_bytes or self.max_output_bytes)


@dataclass(frozen=True)
class ToolRun:
    """The result of one run: exit code (negative: killed by that signal) and its output, capped."""

    returncode: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    #: The tool hit the output limit (killed by ``SIGXFSZ``, or its output reached the limit).
    output_limited: bool = False


@dataclass(frozen=True)
class ToolInfo:
    """Where a media tool was found and its version; ``path`` None when it was not found."""

    name: str
    path: str | None
    version: str | None = None

    @property
    def found(self) -> bool:
        return self.path is not None


def _limit(resource_id: int, value: int) -> None:
    import resource

    try:
        _soft, hard = resource.getrlimit(resource_id)
        if hard != resource.RLIM_INFINITY:
            value = min(value, hard)
        resource.setrlimit(resource_id, (value, value))
    except ValueError, OSError:  # not supported here (macOS refuses some): the deployment limits still apply
        pass


def _child_limits(limits: ToolLimits):  # a preexec_fn: runs in the child before exec
    import resource

    cpu = limits.cpu_seconds if limits.cpu_seconds is not None else int(limits.timeout_seconds) + 1

    def apply() -> None:
        _limit(resource.RLIMIT_CPU, cpu)
        _limit(resource.RLIMIT_AS, limits.memory_bytes)
        _limit(resource.RLIMIT_FSIZE, limits.max_output_bytes)
        _limit(resource.RLIMIT_NOFILE, limits.max_open_files)
        _limit(resource.RLIMIT_CORE, 0)

    return apply


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError, PermissionError:
        process.kill()


def _become_subreaper() -> bool:
    """Make this process the reaper of its orphaned descendants (Linux ``PR_SET_CHILD_SUBREAPER``)."""
    if sys.platform != "linux":
        return False
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(36, 1, 0, 0, 0) == 0  # PR_SET_CHILD_SUBREAPER = 36
    except OSError, AttributeError:
        return False


def _descendants(pid: int) -> list[int]:
    """Every process below *pid* (Linux ``/proc/<pid>/task/*/children``); empty where that is not available."""
    found: list[int] = []
    pending = [pid]
    while pending:
        parent = pending.pop()
        for children in Path(f"/proc/{parent}/task").glob("*/children"):
            try:
                pids = [int(p) for p in children.read_text().split()]
            except OSError, ValueError:
                continue
            found.extend(pids)
            pending.extend(pids)
    return found


def kill_leftovers(keep: frozenset[int] = frozenset()) -> int:
    """Kill every process this one has below it but those in *keep* (there before the run); how many.

    A tool taken over through a decoder bug may fork and ``setsid()`` to
    outlive its process group. As a subreaper this process inherits such an
    orphan, so after each run nothing of the tool is left: it cannot touch
    the output of a later run (they share the worker's user). Processes that
    were there before the run (a Celery pool's children, when the tool runs
    in the worker's main process) are left alone.
    """
    killed = 0
    for _round in range(3):  # killing a parent hands its children to us: look again
        found = [pid for pid in _descendants(os.getpid()) if pid not in keep]
        if not found:
            break
        for pid in found:
            try:
                os.kill(pid, signal.SIGKILL)
                killed += 1
            except ProcessLookupError, PermissionError:
                continue
        for pid in found:
            try:
                os.waitpid(pid, 0)  # only our own children (orphans we inherited) can be reaped here
            except ChildProcessError, OSError:
                continue
    return killed


def run_media_tool(argv: Sequence[str], limits: ToolLimits, *, stdout_to: Path | None = None) -> ToolRun:
    """Run *argv* with *limits* (see the module docstring); never raises for the tool's own failure.

    With *stdout_to*, the tool's standard output goes to that file, created
    here (it must not exist), and is not read back: a converter writes its
    output to ``pipe:1`` and needs no path of its own. Raises ``OSError`` only
    when the binary cannot be started at all (or *stdout_to* cannot be created).
    """
    _become_subreaper()
    before = frozenset(_descendants(os.getpid()))
    with tempfile.TemporaryDirectory(prefix="specivo-media-") as scratch:
        out_path = stdout_to if stdout_to is not None else Path(scratch) / "stdout"
        err_path = Path(scratch) / "stderr"
        out_mode = "xb" if stdout_to is not None else "wb"
        with out_path.open(out_mode) as out, err_path.open("wb") as err:
            process = subprocess.Popen(  # noqa: S603 - an argument list built by the caller, no shell
                list(argv),
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                env=TOOL_ENV,
                cwd=scratch,
                close_fds=True,
                start_new_session=True,
                preexec_fn=_child_limits(limits),  # the task process is single-threaded
            )
            timed_out = False
            try:
                returncode = process.wait(timeout=limits.timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_group(process)
                returncode = process.wait()
            finally:
                if process.returncode is None:  # interrupted (a Celery time limit): leave nothing running
                    _kill_group(process)
                    process.wait()
                kill_leftovers(before)
        stdout = b"" if stdout_to is not None else _read_capped(out_path, limits.capture_bytes)
        stderr = _read_capped(err_path, limits.capture_bytes)
        limited = returncode == -signal.SIGXFSZ or max(len(stdout), len(stderr)) >= limits.capture_bytes
        return ToolRun(returncode, stdout, stderr, timed_out=timed_out, output_limited=limited)


def _read_capped(path: Path, cap: int) -> bytes:
    with path.open("rb") as handle:
        return handle.read(cap + 1)


def resolve_tool(name: str, configured: str) -> str | None:
    """The tool's path: *configured* when set (None if it is not an executable file), else ``name`` on ``PATH``."""
    if configured:
        candidate = Path(configured)
        return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None
    return shutil.which(name)


def tool_version(path: str, name: str) -> str | None:
    """The version ``<tool> -version`` prints on its first line (``ffprobe version 7.1.5-0+deb13u1 ...``)."""
    limits = ToolLimits(timeout_seconds=VERSION_TIMEOUT_SECONDS, memory_bytes=512 * 1024 * 1024, max_output_bytes=65536)
    try:
        run = run_media_tool([path, "-version"], limits)
    except OSError:
        return None
    if run.returncode != 0:
        return None
    first = run.stdout.decode("utf-8", "replace").splitlines()[:1]
    words = first[0].split() if first else []
    if len(words) >= 3 and words[0] == name and words[1] == "version":
        return words[2][:VERSION_MAX]
    return None


def detect_tool(name: str, configured: str) -> ToolInfo:
    """Find *name* (``FFPROBE_PATH`` style override in *configured*) and read its version."""
    path = resolve_tool(name, configured)
    if path is None:
        return ToolInfo(name=name, path=None)
    return ToolInfo(name=name, path=path, version=tool_version(path, name))


@lru_cache
def ffprobe_info() -> ToolInfo:
    """ffprobe as this process found it, once (``FFPROBE_PATH``, else ``PATH``)."""
    return detect_tool("ffprobe", get_media_tool_settings().ffprobe_path)


@lru_cache
def ffmpeg_info() -> ToolInfo:
    """ffmpeg as this process found it, once (``FFMPEG_PATH``, else ``PATH``)."""
    return detect_tool("ffmpeg", get_media_tool_settings().ffmpeg_path)


def make_not_dumpable() -> bool:
    """Mark this process not dumpable (Linux ``PR_SET_DUMPABLE`` 0); whether it worked.

    Forked children keep it; a tool started with ``exec`` does not. So a tool
    taken over through a decoder bug, running as the same user, cannot read
    the worker's ``/proc/<pid>/environ`` or memory (its Valkey password).
    """
    if sys.platform != "linux":
        return False
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(4, 0, 0, 0, 0) == 0  # PR_SET_DUMPABLE = 4
    except OSError, AttributeError:
        return False


def reset_media_tools() -> None:
    """Forget the cached settings and detection (tests, after changing the environment)."""
    get_media_tool_settings.cache_clear()
    ffprobe_info.cache_clear()
    ffmpeg_info.cache_clear()
