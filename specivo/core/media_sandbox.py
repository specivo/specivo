"""The sandbox a media tool runs in: Landlock for paths, seccomp for sockets and ptrace.

This file is two things:

* a module the media worker imports to ask whether this host can sandbox a
  tool (:func:`sandbox_problem`, side-effect free);
* a launcher it runs as a script, ``python -I -S -B media_sandbox.py <spec>
  -- <tool argv>``, after ``prlimit`` has set the resource limits. The
  launcher checks the limits, applies the sandbox to itself and ``exec``s the
  tool, which inherits it and can never leave it.

It imports nothing but the standard library: the launcher runs with ``-S``
(no site packages) and must start fast.

What the sandbox allows (Linux only):

* **Landlock** (kernel 5.13+, unprivileged): read and execute under the system
  directories (:data:`SYSTEM_READ_DIRS`), read a few files
  (:data:`SYSTEM_READ_FILES`), and read and execute the tool's own binary. Nothing else can be
  opened by path: not the recordings (the probed file comes in as an open file
  descriptor), not ``/proc``, not ``/tmp``. No file may be written, created,
  removed or renamed anywhere (seccomp also refuses the size, mode, owner,
  time and attribute changes Landlock does not cover). Where the kernel's Landlock has them, TCP bind
  and connect are refused too, and signals and abstract UNIX sockets are
  scoped to the sandbox (the tool cannot signal the worker).
* **seccomp** (libseccomp through ``ctypes``): ``EPERM`` for every socket call,
  ``ptrace``, ``process_vm_readv``/``writev``, ``io_uring`` (whose operations
  would go around this filter), ``open``/``openat`` with any write flag,
  ``creat`` and the calls that create, remove, rename or link a path, the
  calls that change a file's size, mode, owner, times or extended attributes
  (Landlock does not cover those), and kernel interfaces ffprobe never needs
  (``memfd_create``, keyrings, ``bpf``, ``userfaultfd``, ``perf_event_open``,
  namespaces, mounts, ``personality``, file handles, ``inotify``/``fanotify``);
  signals only to the tool itself (Landlock scopes them only from its ABI 6),
  including through ``fcntl(F_SETOWN/F_SETSIG/F_SETOWN_EX)``; limits,
  scheduling and memory policy only of the tool itself (``prlimit64``,
  ``sched_set*``, ``*_pages``), no ``setpriority``, ``ioprio_set`` or ``kcmp``
  and no ``pidfd_*``; no namespace through ``clone`` (``clone3`` gets
  ``ENOSYS``, so libc falls back to ``clone``). Calls added since Linux 5.1
  are refused by their fixed number (so an older libseccomp cannot leave one
  open), and every call newer than the ones reviewed gets ``ENOSYS``;
  ``ENOSYS`` for ``openat2`` (its flags are out of the filter's reach; libc
  falls back to ``openat``). Every other call is allowed. Calls of another
  architecture (the x32 ABI on x86_64) are killed.

The launcher reports on a status pipe whose descriptor the tool does not
inherit: ``S`` once the sandbox is in place (``U`` in the explicit
unsandboxed mode), then ``E<errno>`` if the ``exec`` itself failed, or
``F<reason>`` (a fixed word) when it could not apply the sandbox, in which
case the tool never starts. The caller treats anything but ``S`` as
"not sandboxed" (:mod:`specivo.core.media_tools`).
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import json
import os
import sys
from collections.abc import Sequence

#: Directories whose files a sandboxed tool may read and execute (those that do not exist are skipped).
SYSTEM_READ_DIRS: tuple[str, ...] = ("/usr", "/lib", "/lib64", "/lib32", "/bin", "/sbin")
#: Single files a sandboxed tool may read: the dynamic loader's cache and harmless devices.
SYSTEM_READ_FILES: tuple[str, ...] = ("/etc/ld.so.cache", "/dev/null", "/dev/urandom")
#: The libseccomp the filter is built with (Debian's ``libseccomp2``).
SECCOMP_LIBRARY = "libseccomp.so.2"

#: Status pipe messages (see the module docstring).
STATUS_SANDBOXED = b"S"
STATUS_UNSANDBOXED = b"U"
STATUS_EXEC_FAILED = b"E"
STATUS_FAILED = b"F"
#: The launcher's exit code when it could not apply the sandbox (the tool did not start).
EXIT_SANDBOX_FAILED = 70
#: The launcher's exit code when the tool could not be started.
EXIT_EXEC_FAILED = 127

# --- Landlock (linux/landlock.h); the syscall numbers are the same on x86_64 and aarch64 ---
_SYS_LANDLOCK_CREATE_RULESET = 444
_SYS_LANDLOCK_ADD_RULE = 445
_SYS_LANDLOCK_RESTRICT_SELF = 446
_LANDLOCK_CREATE_RULESET_VERSION = 1
_LANDLOCK_RULE_PATH_BENEATH = 1
_FS_EXECUTE = 1 << 0
_FS_READ_FILE = 1 << 2
_FS_READ_DIR = 1 << 3
#: Every file-system right of each Landlock ABI version (1: 13 rights, 2: REFER, 3: TRUNCATE, 5: IOCTL_DEV).
_FS_RIGHTS_BY_ABI = {1: (1 << 13) - 1, 2: (1 << 14) - 1, 3: (1 << 15) - 1, 5: (1 << 16) - 1}
#: TCP bind and connect (ABI 4).
_NET_RIGHTS = (1 << 0) | (1 << 1)
#: Abstract UNIX sockets and signals scoped to the sandbox (ABI 6).
_SCOPES = (1 << 0) | (1 << 1)
_PR_SET_NO_NEW_PRIVS = 38
_O_PATH = getattr(os, "O_PATH", 0o10000000)

# --- seccomp (seccomp.h) ---
_SCMP_ACT_ALLOW = 0x7FFF0000
_SCMP_ACT_KILL_PROCESS = 0x80000000
_SCMP_FLTATR_ACT_BADARCH = 1
_SCMP_CMP_MASKED_EQ = 7


def _scmp_act_errno(code: int) -> int:
    return 0x00050000 | (code & 0xFFFF)


#: Open flags that may write or create: each one alone makes an ``open``/``openat`` fail.
#: The same values on x86_64 and aarch64 (``O_TMPFILE``'s own bit is ``__O_TMPFILE``).
WRITE_OPEN_FLAGS: tuple[int, ...] = (
    os.O_WRONLY,
    os.O_RDWR,
    0o100,  # O_CREAT
    0o1000,  # O_TRUNC
    0o2000,  # O_APPEND
    0o20000000,  # __O_TMPFILE
)
#: Calls refused outright with EPERM, on every architecture that has them.
DENIED_CALLS: tuple[str, ...] = (
    "socket",
    "socketpair",
    "connect",
    "bind",
    "listen",
    "accept",
    "accept4",
    "ptrace",
    "process_vm_readv",
    "process_vm_writev",
    "unlinkat",
    "renameat2",
    "mkdirat",
    "linkat",
    "symlinkat",
    "mknodat",
    # Metadata and size changes, which Landlock does not cover (truncate only from its ABI 3).
    "truncate",
    "ftruncate",
    "fchmod",
    "fchmodat",
    "fchown",
    "fchownat",
    "utimensat",
    "setxattr",
    "lsetxattr",
    "fsetxattr",
    "removexattr",
    "lremovexattr",
    "fremovexattr",
    # Kernel attack surface ffprobe never needs.
    "memfd_create",
    "keyctl",
    "add_key",
    "request_key",
    "bpf",
    "userfaultfd",
    "perf_event_open",
    "unshare",
    "setns",
    "mount",
    "umount2",
    "pivot_root",
    "personality",
    "name_to_handle_at",
    "open_by_handle_at",
    "kcmp",
    # Priorities by user or process group would reach the worker (same uid): never needed.
    "setpriority",
    "ioprio_set",
    # Watching directories would show the names of new recordings (Landlock does not cover it).
    "inotify_init1",
    "inotify_add_watch",
    "fanotify_init",
    "fanotify_mark",
)
#: Calls only some architectures have (the old forms of the ``*at`` calls, 32-bit variants).
DENIED_CALLS_IF_PRESENT: tuple[str, ...] = (
    "creat",
    "unlink",
    "rename",
    "renameat",
    "mkdir",
    "rmdir",
    "link",
    "symlink",
    "mknod",
    "truncate64",
    "ftruncate64",
    "chmod",
    "chown",
    "lchown",
    "utime",
    "utimes",
    "futimesat",
    "inotify_init",
)
#: Signal calls and the argument holding the target process: allowed only for the tool itself.
#: Landlock scopes signals only from its ABI 6 (Linux 6.12); this covers older kernels too, so
#: the tool can never signal the worker (which handles SIGTERM and SIGHUP even as PID 1).
SIGNAL_CALLS: tuple[str, ...] = ("kill", "tkill", "tgkill", "rt_sigqueueinfo", "rt_tgsigqueueinfo")
#: ``clone`` flags that make a namespace: refused (``unshare`` and ``setns`` are refused outright).
CLONE_NAMESPACE_FLAGS: tuple[int, ...] = (
    0x00000080,  # CLONE_NEWTIME
    0x00020000,  # CLONE_NEWNS
    0x02000000,  # CLONE_NEWCGROUP
    0x04000000,  # CLONE_NEWUTS
    0x08000000,  # CLONE_NEWIPC
    0x10000000,  # CLONE_NEWUSER
    0x20000000,  # CLONE_NEWPID
    0x40000000,  # CLONE_NEWNET
)
#: Calls that act on another process when the argument at that index names one (0 is the caller).
#: (``setpriority`` and ``ioprio_set`` are refused outright: their user and group forms take 0 too.)
#: Allowed only for the tool itself: it may not change the worker's limits, scheduling or memory.
PROCESS_CALLS: tuple[tuple[str, int], ...] = (
    ("prlimit64", 0),
    ("sched_setaffinity", 0),
    ("sched_setscheduler", 0),
    ("sched_setparam", 0),
    ("sched_setattr", 0),
    ("migrate_pages", 0),
    ("move_pages", 0),
)
#: ``fcntl`` commands that would have the kernel signal another process (``F_SETOWN``,
#: ``F_SETSIG``, ``F_SETOWN_EX``); the kernel reads the command as 32 bits.
FCNTL_SIGNAL_COMMANDS: tuple[int, ...] = (8, 10, 15)

#: Calls added since Linux 5.1, when every architecture took the same numbers: refused by number,
#: so a libseccomp too old to know a name cannot leave it open. ``clone3`` and ``openat2`` get
#: ENOSYS, so libc falls back to ``clone`` and ``openat``, which the filter can read.
GENERIC_DENIED: dict[int, tuple[str, int]] = {
    424: ("pidfd_send_signal", errno.EPERM),
    425: ("io_uring_setup", errno.EPERM),
    426: ("io_uring_enter", errno.EPERM),
    427: ("io_uring_register", errno.EPERM),
    428: ("open_tree", errno.EPERM),
    429: ("move_mount", errno.EPERM),
    430: ("fsopen", errno.EPERM),
    431: ("fsconfig", errno.EPERM),
    432: ("fsmount", errno.EPERM),
    433: ("fspick", errno.EPERM),
    434: ("pidfd_open", errno.EPERM),
    435: ("clone3", errno.ENOSYS),
    437: ("openat2", errno.ENOSYS),
    438: ("pidfd_getfd", errno.EPERM),
    440: ("process_madvise", errno.EPERM),
    442: ("mount_setattr", errno.EPERM),
    443: ("quotactl_fd", errno.EPERM),
    447: ("memfd_secret", errno.EPERM),
    448: ("process_mrelease", errno.EPERM),
    452: ("fchmodat2", errno.EPERM),
    457: ("statmount", errno.EPERM),
    458: ("listmount", errno.EPERM),
    460: ("lsm_set_self_attr", errno.EPERM),
    463: ("setxattrat", errno.EPERM),
    466: ("removexattrat", errno.EPERM),
}
#: Reviewed and allowed among those numbers: close_range (436), faccessat2 (439), epoll_pwait2 (441),
#: the Landlock calls (444-446, which only restrict further), futex_waitv (449),
#: set_mempolicy_home_node (450), cachestat (451), map_shadow_stack (453), the futex2 calls
#: (454-456), lsm_get_self_attr (459), lsm_list_modules (461), mseal (462), getxattrat (464) and
#: listxattrat (465).
HIGHEST_REVIEWED_CALL = 466
#: Every number after the highest reviewed one, up to this, gets ENOSYS: calls added to later
#: kernels are refused until reviewed. libseccomp has no range rule, so each number gets its own
#: rule (cheap: the filter is a search tree). Native calls only: x32 numbers carry bit 30 and are
#: killed as another architecture.
FUTURE_CALLS_UNTIL = 600
#: ``SCMP_CMP_NE``.
_SCMP_CMP_NE = 1
#: ``open``-like calls and the index of their flags argument.
OPEN_CALLS: tuple[tuple[str, int, bool], ...] = (("openat", 2, True), ("open", 1, False))


class SandboxError(RuntimeError):
    """The sandbox could not be applied; ``str()`` is a fixed word, safe to log."""


def _libc() -> ctypes.CDLL:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    return libc


def landlock_abi() -> int:
    """The kernel's Landlock ABI version; 0 when there is none (not Linux, too old, disabled, filtered)."""
    if sys.platform != "linux":
        return 0
    try:
        version = _libc().syscall(
            ctypes.c_long(_SYS_LANDLOCK_CREATE_RULESET), None, ctypes.c_size_t(0), ctypes.c_uint32(1)
        )
    except OSError, AttributeError:
        return 0
    return max(int(version), 0)


def _load_seccomp() -> ctypes.CDLL:
    lib = ctypes.CDLL(SECCOMP_LIBRARY, use_errno=True)
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_syscall_resolve_name.restype = ctypes.c_int
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add_array.restype = ctypes.c_int
    lib.seccomp_rule_add_array.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.POINTER(_ArgCmp),
    ]
    lib.seccomp_attr_set.restype = ctypes.c_int
    lib.seccomp_attr_set.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32]
    lib.seccomp_load.restype = ctypes.c_int
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.restype = None
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    return lib


def sandbox_problem() -> str | None:
    """Why this host cannot sandbox a media tool (a fixed word), or None when it can. No side effects."""
    if sys.platform != "linux":
        return "not_linux"
    if landlock_abi() < 1:
        return "no_landlock"
    try:
        _load_seccomp()
    except OSError, AttributeError:
        return "no_libseccomp"
    return None


# ---------------------------------------------------------------------------
# Landlock
# ---------------------------------------------------------------------------


class _RulesetAttr(ctypes.Structure):
    _fields_ = [
        ("handled_access_fs", ctypes.c_uint64),
        ("handled_access_net", ctypes.c_uint64),
        ("scoped", ctypes.c_uint64),
    ]


class _PathBeneathAttr(ctypes.Structure):
    # The kernel's struct is packed (12 bytes) and reads only those: the padding ctypes adds is at the end.
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def _fs_rights(abi: int) -> int:
    return _FS_RIGHTS_BY_ABI[max(version for version in _FS_RIGHTS_BY_ABI if version <= abi)]


def _ruleset_attr(abi: int) -> tuple[_RulesetAttr, int]:
    """The ruleset for *abi*: every right it knows is handled (so refused unless a rule allows it)."""
    attr = _RulesetAttr(handled_access_fs=_fs_rights(abi))
    size = ctypes.sizeof(ctypes.c_uint64)
    if abi >= 4:
        attr.handled_access_net = _NET_RIGHTS
        size += ctypes.sizeof(ctypes.c_uint64)
    if abi >= 6:
        attr.scoped = _SCOPES
        size += ctypes.sizeof(ctypes.c_uint64)
    return attr, size


def _add_path_rule(libc: ctypes.CDLL, ruleset: int, path: str, access: int) -> None:
    try:
        fd = os.open(path, _O_PATH | os.O_CLOEXEC)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SandboxError("landlock_path") from exc
    try:
        rule = _PathBeneathAttr(allowed_access=access, parent_fd=fd)
        done = libc.syscall(
            ctypes.c_long(_SYS_LANDLOCK_ADD_RULE),
            ctypes.c_int(ruleset),
            ctypes.c_int(_LANDLOCK_RULE_PATH_BENEATH),
            ctypes.byref(rule),
            ctypes.c_uint32(0),
        )
        if done != 0:
            raise SandboxError("landlock_rule")
    finally:
        os.close(fd)


def apply_landlock(executables: Sequence[str]) -> int:
    """Restrict this process (and what it ``exec``s) to reading the system paths and running *executables*.

    Returns the kernel's Landlock ABI version.

    Raises :class:`SandboxError` when the kernel has no Landlock or any step fails.
    """
    abi = landlock_abi()
    if abi < 1:
        raise SandboxError("no_landlock")
    libc = _libc()
    attr, size = _ruleset_attr(abi)
    ruleset = int(
        libc.syscall(
            ctypes.c_long(_SYS_LANDLOCK_CREATE_RULESET), ctypes.byref(attr), ctypes.c_size_t(size), ctypes.c_uint32(0)
        )
    )
    if ruleset < 0:
        raise SandboxError("landlock_ruleset")
    try:
        for directory in SYSTEM_READ_DIRS:
            _add_path_rule(libc, ruleset, directory, _FS_READ_FILE | _FS_READ_DIR | _FS_EXECUTE)
        for path in SYSTEM_READ_FILES:
            _add_path_rule(libc, ruleset, path, _FS_READ_FILE)
        for path in executables:
            _add_path_rule(libc, ruleset, path, _FS_READ_FILE | _FS_EXECUTE)
        if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            raise SandboxError("no_new_privs")
        if libc.syscall(ctypes.c_long(_SYS_LANDLOCK_RESTRICT_SELF), ctypes.c_int(ruleset), ctypes.c_uint32(0)) != 0:
            raise SandboxError("landlock_restrict")
    finally:
        os.close(ruleset)
    return abi


# ---------------------------------------------------------------------------
# seccomp
# ---------------------------------------------------------------------------


class _ArgCmp(ctypes.Structure):
    _fields_ = [
        ("arg", ctypes.c_uint),
        ("op", ctypes.c_int),
        ("datum_a", ctypes.c_uint64),
        ("datum_b", ctypes.c_uint64),
    ]


def _resolve(lib: ctypes.CDLL, name: str, required: bool) -> int | None:
    number = int(lib.seccomp_syscall_resolve_name(name.encode()))
    if number >= 0:
        return number
    if required:
        raise SandboxError("seccomp_resolve")
    return None


def _deny(lib: ctypes.CDLL, ctx: int, number: int, code: int, compare: _ArgCmp | None = None) -> None:
    if compare is None:
        done = lib.seccomp_rule_add_array(ctx, _scmp_act_errno(code), number, 0, None)
    else:
        done = lib.seccomp_rule_add_array(ctx, _scmp_act_errno(code), number, 1, ctypes.byref(compare))
    if done != 0:
        raise SandboxError("seccomp_rule")


def _add_rules(lib: ctypes.CDLL, ctx: int) -> None:
    for name in DENIED_CALLS:
        _deny(lib, ctx, _resolve(lib, name, required=True), errno.EPERM)  # type: ignore[arg-type]
    for name in DENIED_CALLS_IF_PRESENT:
        number = _resolve(lib, name, required=False)
        if number is not None:
            _deny(lib, ctx, number, errno.EPERM)
    for number, (_name, code) in GENERIC_DENIED.items():
        _deny(lib, ctx, number, code)
    for number in range(HIGHEST_REVIEWED_CALL + 1, FUTURE_CALLS_UNTIL):
        _deny(lib, ctx, number, errno.ENOSYS)
    _add_open_rules(lib, ctx)
    _add_process_rules(lib, ctx)


def _add_open_rules(lib: ctypes.CDLL, ctx: int) -> None:
    for name, flags_arg, required in OPEN_CALLS:
        number = _resolve(lib, name, required)
        if number is None:
            continue
        for flag in WRITE_OPEN_FLAGS:
            _deny(lib, ctx, number, errno.EPERM, _ArgCmp(flags_arg, _SCMP_CMP_MASKED_EQ, flag, flag))


def _add_process_rules(lib: ctypes.CDLL, ctx: int) -> None:
    """Signals and process calls only for the tool itself; no new namespaces through ``clone``."""
    own = os.getpid()  # the tool's pid too: ``exec`` keeps it
    for name in SIGNAL_CALLS:
        _deny(lib, ctx, _resolve(lib, name, required=True), errno.EPERM, _ArgCmp(0, _SCMP_CMP_NE, own, 0))  # type: ignore[arg-type]
    for name, index in PROCESS_CALLS:
        _deny(lib, ctx, _resolve(lib, name, required=True), errno.EPERM, _ArgCmp(index, _SCMP_CMP_NE, 0, 0))  # type: ignore[arg-type]
    for name, required in (("fcntl", True), ("fcntl64", False)):
        number = _resolve(lib, name, required)
        for command in FCNTL_SIGNAL_COMMANDS if number is not None else ():
            _deny(lib, ctx, number, errno.EPERM, _ArgCmp(1, _SCMP_CMP_MASKED_EQ, 0xFFFFFFFF, command))  # type: ignore[arg-type]
    clone = _resolve(lib, "clone", required=True)
    for flag in CLONE_NAMESPACE_FLAGS:
        _deny(lib, ctx, clone, errno.EPERM, _ArgCmp(0, _SCMP_CMP_MASKED_EQ, flag, flag))  # type: ignore[arg-type]


def apply_seccomp() -> None:
    """Load the filter (see the module docstring) into this process; :class:`SandboxError` when it cannot."""
    try:
        lib = _load_seccomp()
    except OSError, AttributeError:
        raise SandboxError("no_libseccomp") from None
    ctx = lib.seccomp_init(_SCMP_ACT_ALLOW)
    if not ctx:
        raise SandboxError("seccomp_init")
    try:
        # A call of another architecture (x32, i386) kills the whole process where the kernel and
        # libseccomp can say so; else libseccomp's default kills the calling thread (the call is
        # refused either way; a stuck process ends at the wall-clock timeout).
        lib.seccomp_attr_set(ctx, _SCMP_FLTATR_ACT_BADARCH, _SCMP_ACT_KILL_PROCESS)
        _add_rules(lib, ctx)
        if lib.seccomp_load(ctx) != 0:
            raise SandboxError("seccomp_load")
    finally:
        lib.seccomp_release(ctx)


# ---------------------------------------------------------------------------
# The launcher
# ---------------------------------------------------------------------------

#: ``resource`` names of the limits the launcher checks (sandboxed) or sets (unsandboxed).
LIMIT_NAMES: tuple[str, ...] = ("RLIMIT_AS", "RLIMIT_CPU", "RLIMIT_FSIZE", "RLIMIT_NOFILE", "RLIMIT_CORE")


def check_limits(limits: dict[str, int]) -> None:
    """Raise :class:`SandboxError` unless each limit's soft and hard values are at most the one asked for."""
    import resource

    for name, value in limits.items():
        soft, hard = resource.getrlimit(getattr(resource, name))
        if soft == resource.RLIM_INFINITY or hard == resource.RLIM_INFINITY or max(soft, hard) > value:
            raise SandboxError("limits")


def set_limits(limits: dict[str, int]) -> None:
    """Set each limit as far as this host allows (the explicit unsandboxed mode only)."""
    import resource

    for name, value in limits.items():
        resource_id = getattr(resource, name)
        try:
            _soft, hard = resource.getrlimit(resource_id)
            if hard != resource.RLIM_INFINITY:
                value = min(value, hard)
            resource.setrlimit(resource_id, (value, value))
        except ValueError, OSError:  # macOS refuses some
            pass


def _say(status_fd: int, message: bytes) -> None:
    with contextlib.suppress(OSError):
        os.write(status_fd, message)


def _prepare(spec: dict[str, object]) -> bytes:
    """Apply what *spec* asks for; the status to report. Raises :class:`SandboxError`."""
    limits = {name: int(value) for name, value in dict(spec.get("limits") or {}).items() if name in LIMIT_NAMES}  # type: ignore[call-overload]
    if not spec.get("sandbox"):
        set_limits(limits)
        return STATUS_UNSANDBOXED
    if set(limits) != set(LIMIT_NAMES):
        raise SandboxError("limits")
    check_limits(limits)
    apply_landlock([str(path) for path in list(spec.get("executables") or [])])  # type: ignore[call-overload]
    apply_seccomp()
    return STATUS_SANDBOXED


def main(args: Sequence[str]) -> int:
    """``<spec JSON> -- <tool argv>``: apply the sandbox, report on the status pipe, ``exec`` the tool."""
    if len(args) < 3 or args[1] != "--":
        return EXIT_SANDBOX_FAILED
    spec = json.loads(args[0])
    status_fd = int(spec["status_fd"])
    os.set_inheritable(status_fd, False)  # the tool never gets the status pipe
    try:
        status = _prepare(spec)
    except SandboxError as exc:
        _say(status_fd, STATUS_FAILED + str(exc).encode())
        return EXIT_SANDBOX_FAILED
    except Exception:  # noqa: BLE001 - fail closed on anything unexpected; the tool must not start
        _say(status_fd, STATUS_FAILED + b"launcher")
        return EXIT_SANDBOX_FAILED
    _say(status_fd, status)
    argv = list(args[2:])
    try:
        os.execv(argv[0], argv)  # noqa: S606 - the caller's argument list, no shell
    except OSError as exc:
        _say(status_fd, STATUS_EXEC_FAILED + str(exc.errno or 0).encode())
    return EXIT_EXEC_FAILED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
