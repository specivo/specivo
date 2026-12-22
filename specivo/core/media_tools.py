"""Run a native media tool (ffprobe) on an untrusted file, with limits.

Media tools parse files people uploaded, so a crafted file may exploit a bug
in a decoder. Every run goes through :func:`run_media_tool`, which gives the
tool as little as possible:

* an argument list, never a shell; the caller puts ``--`` before the path;
* a clean environment (a fixed ``PATH`` and ``LC_ALL=C`` only): no secrets
  of the worker reach the tool, which is started by its full path;
* no standard input, and every other file descriptor closed;
* its own process group, killed whole on the wall-clock timeout;
* resource limits set by ``prlimit`` before the tool starts: CPU seconds,
  address space, the size of any file it writes (its standard output and
  error go to files, so the same limit caps how much output is read back),
  open files, and no core dumps;
* a sandbox (:mod:`specivo.core.media_sandbox`) applied by a small launcher
  that then ``exec``s the tool: Landlock lets it read only the system
  libraries and its own binary, so the file it probes comes in as an open
  file descriptor (``pass_fds``), and it can write, create or remove no
  file; seccomp refuses sockets, ``ptrace`` and ``process_vm_*``. Fail
  closed: when ``prlimit``, Landlock or seccomp is missing, or the launcher
  does not confirm the sandbox, the run raises :class:`SandboxUnavailableError`
  and the tool does not run (``MEDIA_ALLOW_UNSANDBOXED`` relaxes that for
  development hosts only);
* the worker's own unprivileged user (the image runs as uid 10001), in a
  worker process that is not dumpable (:func:`require_not_dumpable`): a tool
  taken over through a decoder bug, though it runs as the same user, cannot
  read the worker's ``/proc/<pid>/environ`` or memory (its Valkey password);
* after the run, its process group and anything that left it (``setsid``)
  are killed (:func:`kill_leftovers`).


The isolation around the process is the deployment's: the bundled Compose
file runs these tasks in the ``celery-media`` service only, on a queue of
their own (``MEDIA_QUEUE``), on a network that reaches Valkey and nothing
else, without the database URL or the secret key, with the attachments
mounted read-only, a read-only root file system, no capabilities and CPU,
memory and process limits (see ``docker-compose.yml``).

Settings come from :class:`MediaToolSettings`, which reads only its own
variables: the media worker runs without the database URL and secret key that
the main :class:`~specivo.core.config.Settings` requires.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from specivo.core import media_sandbox

logger = logging.getLogger(__name__)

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
#: How long a failed ffprobe detection stands before the next call detects again: a burst of probes
#: does not run ``ffprobe -version`` for each, and ffprobe installed later is noticed within this time.
FAILED_DETECTION_RETRY_SECONDS = 60.0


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
    #: Run media tools in a worker that is not the isolated one (``MEDIA_QUEUE=celery``, installs
    #: without Compose). Off: such a worker refuses, and the metadata is ``unavailable: not_isolated``.
    media_allow_unisolated: bool = False
    #: Run media tools without the sandbox (seccomp, Landlock, prlimit) where this host cannot apply
    #: it: development and test hosts only (macOS). Off: such a host refuses, and the metadata is
    #: ``unavailable: sandbox_unavailable``. Where the sandbox works, it is always used; the isolated
    #: media worker on Linux ignores this setting.
    media_allow_unsandboxed: bool = False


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


#: Where ``prlimit`` (util-linux) is looked for; only these, never the worker's ``PATH``.
PRLIMIT_SEARCH_PATH = "/usr/bin:/bin"


class SandboxUnavailableError(RuntimeError):
    """The media tool could not be sandboxed; it did not run. ``str()`` is a fixed word, safe to log."""


@dataclass(frozen=True)
class SandboxPlan:
    """How a tool is started: under ``prlimit`` and the sandbox, or (explicitly allowed) without them."""

    sandboxed: bool
    prlimit: str | None = None


def _prlimit_path() -> str | None:
    return shutil.which("prlimit", path=PRLIMIT_SEARCH_PATH)


def sandbox_problem() -> str | None:
    """Why this host cannot run a media tool sandboxed (a fixed word), or None when it can."""
    if _prlimit_path() is None:
        return "no_prlimit"
    return media_sandbox.sandbox_problem()


def sandbox_plan() -> SandboxPlan:
    """The plan for the next run; :class:`SandboxUnavailableError` when the sandbox is missing and not waived."""
    problem = sandbox_problem()
    if problem is None:
        return SandboxPlan(sandboxed=True, prlimit=_prlimit_path())
    if get_media_tool_settings().media_allow_unsandboxed and not (in_media_worker() and sys.platform == "linux"):
        _warn_unsandboxed(problem)
        return SandboxPlan(sandboxed=False)
    raise SandboxUnavailableError(problem)


@lru_cache
def _warn_unsandboxed(problem: str) -> None:
    logger.warning("Media tools run without their sandbox (%s): MEDIA_ALLOW_UNSANDBOXED is set", problem)


def _bounded(resource_name: str, value: int) -> int:
    """*value*, lowered to this process's hard limit (an unprivileged ``prlimit`` cannot raise it)."""
    import resource

    _soft, hard = resource.getrlimit(getattr(resource, resource_name))
    return value if hard == resource.RLIM_INFINITY else min(value, hard)


def rlimits(limits: ToolLimits) -> dict[str, int]:
    """The resource limits of a run, by ``resource`` name."""
    cpu = limits.cpu_seconds if limits.cpu_seconds is not None else int(limits.timeout_seconds) + 1
    wanted = {
        "RLIMIT_AS": limits.memory_bytes,
        "RLIMIT_CPU": cpu,
        "RLIMIT_FSIZE": limits.max_output_bytes,
        "RLIMIT_NOFILE": limits.max_open_files,
        "RLIMIT_CORE": 0,
    }
    return {name: _bounded(name, value) for name, value in wanted.items()}


#: ``prlimit`` option of each limit.
_PRLIMIT_OPTIONS = {
    "RLIMIT_AS": "--as",
    "RLIMIT_CPU": "--cpu",
    "RLIMIT_FSIZE": "--fsize",
    "RLIMIT_NOFILE": "--nofile",
    "RLIMIT_CORE": "--core",
}


def sandbox_command(argv: Sequence[str], limits: ToolLimits, status_fd: int, plan: SandboxPlan) -> list[str]:
    """The argument list that runs *argv* under ``prlimit`` and the sandbox launcher (see the module docstring).

    ``prlimit --as=… --cpu=… --fsize=… --nofile=… --core=0 -- python -I -S -B
    media_sandbox.py <spec> -- <argv>``. The launcher checks the limits,
    applies Landlock and seccomp, reports on *status_fd* and ``exec``s *argv*.
    Unsandboxed (explicitly allowed only) the launcher sets the limits itself.
    """
    values = rlimits(limits)
    spec = {"status_fd": status_fd, "sandbox": plan.sandboxed, "limits": values, "executables": [argv[0]]}
    launcher = [sys.executable, "-I", "-S", "-B", media_sandbox.__file__, json.dumps(spec), "--", *argv]
    if not plan.sandboxed:
        return launcher
    if plan.prlimit is None:
        raise SandboxUnavailableError("no_prlimit")
    prlimit = [plan.prlimit, *(f"{_PRLIMIT_OPTIONS[name]}={value}" for name, value in values.items())]
    return [*prlimit, "--", *launcher]


def _launch_status(status_fd: int) -> bytes:
    """What the launcher reported (empty when it never ran: ``prlimit`` failed)."""
    os.set_blocking(status_fd, False)
    try:
        return os.read(status_fd, 64)
    except BlockingIOError:
        return b""


def _check_launch(status: bytes, plan: SandboxPlan) -> None:
    """Raise unless the launcher confirmed what *plan* asked for; ``OSError`` when the tool could not start."""
    expected = media_sandbox.STATUS_SANDBOXED if plan.sandboxed else media_sandbox.STATUS_UNSANDBOXED
    if not status.startswith(expected):
        reason = status[1:].decode("ascii", "replace") if status.startswith(media_sandbox.STATUS_FAILED) else ""
        logger.error("Media tool refused: its sandbox could not be applied (%s)", reason or "no launcher report")
        raise SandboxUnavailableError(reason or "no_report")
    rest = status[len(expected) :]
    if rest.startswith(media_sandbox.STATUS_EXEC_FAILED):
        code = int(rest[1:]) if rest[1:].isdigit() else 0
        raise OSError(code or errno.ENOEXEC, "the media tool could not be started")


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
        return bool(libc.prctl(36, 1, 0, 0, 0) == 0)  # PR_SET_CHILD_SUBREAPER = 36
    except OSError, AttributeError:
        return False


#: How long the clean-up after a run may take before it gives up (and logs what is left).
LEFTOVER_DEADLINE_SECONDS = 5.0
_LEFTOVER_POLL_SECONDS = 0.02

#: A process as seen once: its pid and its start time (``/proc/<pid>/stat`` field 22), so a reused
#: pid is never taken for the process that was there before.
type ProcessKey = tuple[int, int]


def _start_time(pid: int) -> int | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    # The command name (field 2) may hold spaces and parentheses: count from the last ")".
    fields = stat.rsplit(")", 1)[-1].split()
    try:
        return int(fields[19])  # field 22 overall
    except IndexError, ValueError:
        return None


def _descendants(pid: int) -> list[ProcessKey]:
    """Every process below *pid* with its start time (Linux ``/proc``); empty where that is not available."""
    found: list[ProcessKey] = []
    pending = [pid]
    while pending:
        parent = pending.pop()
        for children in Path(f"/proc/{parent}/task").glob("*/children"):
            try:
                pids = [int(p) for p in children.read_text().split()]
            except OSError, ValueError:
                continue
            for child in pids:
                started = _start_time(child)
                if started is not None:
                    found.append((child, started))
                    pending.append(child)
    return found


def _reap(pids: set[int]) -> None:
    """Collect the exit of those of *pids* that are this process's children, without blocking."""
    for pid in list(pids):
        try:
            done, _status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:  # not ours (yet): its parent reaps it, or it is handed to us later
            pids.discard(pid)
            continue
        if done:
            pids.discard(pid)


def kill_leftovers(keep: frozenset[ProcessKey] = frozenset(), deadline: float = LEFTOVER_DEADLINE_SECONDS) -> int:
    """Kill every process below this one but those in *keep* (there before the run); how many were signalled.

    The tool runs in its own process group, which is killed first, but a tool
    taken over through a decoder bug may ``setsid()`` out of it. This process
    is a subreaper (:func:`_become_subreaper`), so such an orphan is handed
    to it instead of to init and shows up here; the scan repeats, without
    blocking, until nothing is left or *deadline* seconds have passed (then it
    logs what is left). So nothing of a run survives to touch a later run's
    output (they share the worker's user). The media worker's pids limit
    bounds how many processes a fork loop can make in the meantime.
    """
    import time

    signalled: set[int] = set()
    unreaped: set[int] = set()
    stop = time.monotonic() + deadline
    while True:
        left = [pid for pid, _started in _descendants(os.getpid()) if (pid, _started) not in keep]
        if not left and not unreaped:
            return len(signalled)
        if time.monotonic() >= stop:
            _give_up_cleaning(len(left) + len(unreaped), deadline)
            return len(signalled)
        fresh = _kill_all(pid for pid in left if pid not in signalled)
        signalled |= fresh
        # Everything still listed, not only what was just signalled: a process killed while it was
        # someone else's child is handed to this subreaper later, as a zombie, and must be reaped then.
        unreaped |= fresh | set(left)
        _reap(unreaped)
        time.sleep(_LEFTOVER_POLL_SECONDS)


def _kill_all(pids: Iterable[int]) -> set[int]:
    """SIGKILL *pids*; those that were signalled."""
    done: set[int] = set()
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError, PermissionError:
            continue
        done.add(pid)
    return done


def _give_up_cleaning(left: int, deadline: float) -> None:
    import logging

    logging.getLogger(__name__).error("Media tool clean-up: %d processes still left after %.0f s", left, deadline)
    if in_media_worker() and os.getpid() == 1:
        # The isolated worker is PID 1 of its container: exiting kills every process in it,
        # and Compose starts it again.
        os._exit(1)


def run_media_tool(argv: Sequence[str], limits: ToolLimits, *, pass_fds: Sequence[int] = ()) -> ToolRun:
    """Run *argv* with *limits* in the sandbox (see the module docstring); never raises for the tool's own failure.

    *pass_fds* are open descriptors the tool inherits under the same numbers
    (the file it probes). Raises ``OSError`` only when the binary cannot be
    started at all, :class:`NotIsolatedError` in the isolated media worker when
    this process cannot be made not dumpable, and :class:`SandboxUnavailableError`
    when the sandbox cannot be applied (in both cases the tool does not run).
    """
    require_not_dumpable()
    plan = sandbox_plan()
    _become_subreaper()
    before = frozenset(_descendants(os.getpid()))
    status_read, status_write = os.pipe()
    handed_over = False
    try:
        with tempfile.TemporaryDirectory(prefix="specivo-media-") as scratch:
            command = sandbox_command(argv, limits, status_write, plan)
            handed_over = True  # _run_in closes it
            run = _run_in(scratch, command, limits, before, pass_fds, status_write)
            status = _launch_status(status_read)
            if not status and run.timed_out:  # stopped before the launcher got to exec: nothing ran
                return run
            _check_launch(status, plan)
            return run
    finally:
        os.close(status_read)
        if not handed_over:
            os.close(status_write)


def _run_in(
    scratch: str,
    command: list[str],
    limits: ToolLimits,
    before: frozenset[ProcessKey],
    pass_fds: Sequence[int],
    status_write: int,
) -> ToolRun:
    """Start *command* in *scratch*, wait for it within the limits, clean up; its output. Closes *status_write*."""
    out_path = Path(scratch) / "stdout"
    err_path = Path(scratch) / "stderr"
    try:
        with out_path.open("wb") as out, err_path.open("wb") as err:
            process = subprocess.Popen(  # noqa: S603 - an argument list built here and by the caller, no shell
                command,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                env=TOOL_ENV,
                cwd=scratch,
                close_fds=True,
                pass_fds=(*pass_fds, status_write),
                process_group=0,
            )
    finally:
        os.close(status_write)  # only the launcher holds it now: its report ends when it execs the tool
    return _wait(process, out_path, err_path, limits, before)


def _wait(
    process: subprocess.Popen[bytes], out_path: Path, err_path: Path, limits: ToolLimits, before: frozenset[ProcessKey]
) -> ToolRun:
    """Wait for *process* within the limits, kill what it leaves, and read its capped output."""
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
        # Whatever the tool left in its group, then whatever left the group (setsid).
        _kill_group(process)
        kill_leftovers(before)
    stdout = _read_capped(out_path, limits.max_output_bytes)
    stderr = _read_capped(err_path, limits.max_output_bytes)
    limited = returncode == -signal.SIGXFSZ or max(len(stdout), len(stderr)) >= limits.max_output_bytes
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
    except OSError, NotIsolatedError, SandboxUnavailableError:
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


class ToolDetection:
    """A tool detection kept while it succeeds; a failed one is tried again after a pause.

    A success (the tool found and answering ``-version``) is kept until
    :meth:`redetect` or :meth:`clear`. A failure is kept only for
    *retry_seconds* (monotonic clock), so one failed check at worker start does
    not make every later probe fail until the worker restarts.
    """

    def __init__(
        self,
        detect: Callable[[], ToolInfo],
        retry_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._detect = detect
        self._retry_seconds = retry_seconds
        self.clock = clock
        self._lock = threading.Lock()
        self._found: ToolInfo | None = None
        self._failed: ToolInfo | None = None
        self._failed_at = 0.0

    def get(self) -> ToolInfo:
        """The kept success, the failure while its pause lasts, else a new detection."""
        with self._lock:
            if self._found is not None:
                return self._found
            if self._failed is not None and self.clock() - self._failed_at < self._retry_seconds:
                return self._failed
            return self._run()

    def redetect(self) -> ToolInfo:
        """Detect again now, whatever is kept, and keep the result as :meth:`get` would."""
        with self._lock:
            return self._run()

    def clear(self) -> None:
        """Forget what is kept."""
        with self._lock:
            self._found = self._failed = None

    def _run(self) -> ToolInfo:
        info = self._detect()
        if info.found and info.version is not None:
            self._found, self._failed = info, None
        else:
            self._found, self._failed, self._failed_at = None, info, self.clock()
        return info


def _detect_ffprobe() -> ToolInfo:
    return detect_tool("ffprobe", get_media_tool_settings().ffprobe_path)


#: ffprobe as this process found it (``FFPROBE_PATH``, else ``PATH``).
FFPROBE_DETECTION = ToolDetection(_detect_ffprobe, FAILED_DETECTION_RETRY_SECONDS)


def ffprobe_info() -> ToolInfo:
    """ffprobe as this process found it: a success is kept, a failure is checked again after a minute."""
    return FFPROBE_DETECTION.get()


def redetect_ffprobe() -> ToolInfo:
    """Detect ffprobe again now (the hourly tools report), so a changed or removed binary is noticed.

    The detection is kept per process: this refreshes the process that runs it, which with the
    shipped solo-pool media worker is the whole worker; prefork children refresh on their own.
    """
    return FFPROBE_DETECTION.redetect()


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
        return bool(libc.prctl(4, 0, 0, 0, 0) == 0)  # PR_SET_DUMPABLE = 4
    except OSError, AttributeError:
        return False


class NotIsolatedError(RuntimeError):
    """The isolated media worker could not protect itself; no tool may run in it."""


def in_media_worker() -> bool:
    """Whether this process is the isolated media worker (``SPECIVO_MEDIA_WORKER=1``)."""
    return os.environ.get("SPECIVO_MEDIA_WORKER") == "1"


#: Where not being dumpable is required of the media worker: Linux, where it runs (the container) and
#: where ``/proc`` would show its environment. Elsewhere (a developer's macOS) there is no such switch.
NOT_DUMPABLE_REQUIRED = sys.platform == "linux"


def require_not_dumpable() -> None:
    """In the isolated media worker, make this process not dumpable or raise :class:`NotIsolatedError`.

    Fail closed: a tool must never run next to a worker whose environment
    (the Valkey password) and memory a taken-over tool could read through
    ``/proc`` as the same user. Elsewhere (tests, ``MEDIA_ALLOW_UNISOLATED``
    installs, which accept running tools beside the main secrets) it does nothing.
    """
    if not in_media_worker() or make_not_dumpable() or not NOT_DUMPABLE_REQUIRED:
        return
    raise NotIsolatedError("could not mark the media worker not dumpable (PR_SET_DUMPABLE)")


def reset_media_tools() -> None:
    """Forget the cached settings and detection (tests, after changing the environment)."""
    get_media_tool_settings.cache_clear()
    FFPROBE_DETECTION.clear()
