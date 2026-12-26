"""Raw message files under ``MAIL_IN_STORAGE_DIR``.

One file per message, named by the SHA-256 of its bytes (``<hex>.eml``), mode
0600, in a directory created 0700. A file is written to a temporary name in
the same directory and renamed into place, so a reader never sees half a
message. Only names of that exact shape are ever read or removed, so a value
in the database can never point outside the directory.

Raw mail holds quoted notification text and personal data: it is kept only
for ``MAIL_IN_RAW_RETENTION_DAYS`` (see :mod:`specivo.services.inbound_mail.retention`).
"""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path

from specivo.core.config import get_settings
from specivo.core.files import open_regular

_NAME = re.compile(r"^[0-9a-f]{64}\.eml$")
_WRITE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
_FILE_MODE = 0o600
_DIR_MODE = 0o700


class RawFileError(OSError):
    """A raw file name is not one this module wrote."""


class RawFileTooLargeError(RawFileError):
    """A stored file is larger than the size limit it is read with."""


def _ensure_dir(directory: Path) -> None:
    """Create *directory* 0700, and tighten it to 0700 when it exists with group or other access."""
    directory.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
    if directory.stat().st_mode & 0o077:
        os.chmod(directory, _DIR_MODE)


def _fsync_dir(directory: Path) -> None:
    """Make a rename in *directory* durable (a no-op where directories cannot be opened)."""
    try:
        fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def storage_dir() -> Path:
    """The directory raw messages live in (``MAIL_IN_STORAGE_DIR``)."""
    return Path(get_settings().mail_in_storage_dir)


def file_name(raw_sha256: str) -> str:
    """The file name of the message whose bytes hash to *raw_sha256*."""
    name = f"{raw_sha256}.eml"
    if not _NAME.match(name):
        raise RawFileError("not a SHA-256 hex digest")
    return name


def _path(name: str) -> Path:
    if not _NAME.match(name):
        raise RawFileError("not a raw message file name")
    return storage_dir() / name


def write_raw(raw: bytes, raw_sha256: str) -> tuple[str, bool]:
    """Store *raw* and return ``(file name, created)``.

    ``created`` is False when a file with these bytes is already there (same
    name, so same content): the caller must not remove it on a rollback.
    Blocking; run it in a thread from async code.
    """
    name = file_name(raw_sha256)
    directory = storage_dir()
    _ensure_dir(directory)
    target = directory / name
    if target.is_file() and not target.is_symlink():
        # Left by an earlier attempt that did not commit: now it is this row's file, and
        # its age (which the orphan purge goes by) starts again.
        os.utime(target)
        return name, False
    partial = directory / f".{uuid.uuid4().hex}.part"
    fd = os.open(partial, _WRITE_FLAGS, _FILE_MODE)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(partial, target)
        _fsync_dir(directory)
    finally:
        partial.unlink(missing_ok=True)
    return name, True


def read_raw_prefix(name: str, *, limit: int) -> bytes:
    """Read at most the first *limit* bytes without following symlinks. Blocking."""
    with open_regular(_path(name)) as handle:
        return handle.read(limit)


def read_raw(name: str, *, limit: int) -> bytes:
    """The bytes of the stored message *name*, at most *limit* (raises :class:`RawFileTooLargeError` above it).

    Raises :class:`FileNotFoundError` when the file is gone. Blocking.
    """
    data = read_raw_prefix(name, limit=limit + 1)
    if len(data) > limit:
        raise RawFileTooLargeError("raw message larger than the limit")
    return data


def raw_exists(name: str) -> bool:
    """Whether the stored message *name* is there (a regular file, not a link). Blocking."""
    path = _path(name)
    return path.is_file() and not path.is_symlink()


def delete_raw(name: str) -> bool:
    """Remove the stored message *name*; returns whether a file was removed. Blocking."""
    path = _path(name)
    try:
        if path.is_symlink() or not path.is_file():
            return False
        path.unlink()
    except FileNotFoundError:
        return False
    return True
