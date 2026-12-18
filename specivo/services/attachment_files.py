"""Unlink managed attachment files without following storage subdirectory symlinks."""

from __future__ import annotations

import logging
import os
import re
import shutil
import stat
from contextlib import ExitStack, suppress
from datetime import date
from pathlib import Path

from specivo.core.constants import MEETING_MEDIA_SUBDIR

logger = logging.getLogger(__name__)

THUMBNAIL_DIR = "thumbnails"
_MANAGED_DIRECTORIES = {Path(), Path(MEETING_MEDIA_SUBDIR), Path(THUMBNAIL_DIR)}


def unlink_stored_file(root: Path, relative: Path, *, older_than: float | None = None) -> bool:
    """Unlink a file beneath the resolved storage root, optionally after checking its age."""
    if relative.parent not in _MANAGED_DIRECTORIES or relative.name in {"", ".."}:
        return False

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        with ExitStack() as stack:
            directory = os.open(root, flags)
            stack.callback(os.close, directory)
            if relative.parent != Path():
                directory = os.open(relative.parent, flags, dir_fd=directory)
                stack.callback(os.close, directory)
            name = relative.name
            if older_than is not None:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_mtime >= older_than:
                    return False
            os.unlink(name, dir_fd=directory)
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning("Could not remove attachment file %s: %s", relative, exc)
        return False
    return True


#: Where the nightly file sweep moves the files it takes away, one folder per UTC day.
SWEEP_TRASH_DIR = ".sweep-trash"
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _child_dir(parent: int, name: str, stack: ExitStack, *, create: bool = False) -> int:
    if create:
        with suppress(FileExistsError):
            os.mkdir(name, dir_fd=parent)
    directory = os.open(name, _DIR_FLAGS, dir_fd=parent)
    stack.callback(os.close, directory)
    return directory


def quarantine_stored_file(root: Path, relative: Path, day: date, *, older_than: float) -> bool:
    """Move a managed file to ``<root>/.sweep-trash/<day>/<relative>`` on the same filesystem.

    Like :func:`unlink_stored_file`: no symlink is followed on either side, and
    only a regular file last changed before *older_than* moves.
    """
    if relative.parent not in _MANAGED_DIRECTORIES or relative.name in {"", ".."}:
        return False
    try:
        with ExitStack() as stack:
            top = os.open(root, _DIR_FLAGS)
            stack.callback(os.close, top)
            source = top
            for part in relative.parent.parts:
                source = _child_dir(source, part, stack)
            info = os.stat(relative.name, dir_fd=source, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_mtime >= older_than:
                return False
            target = top
            for part in (SWEEP_TRASH_DIR, day.isoformat(), *relative.parent.parts):
                target = _child_dir(target, part, stack, create=True)
            os.rename(relative.name, relative.name, src_dir_fd=source, dst_dir_fd=target)
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.warning("Could not move attachment file %s to the sweep trash: %s", relative, exc)
        return False
    return True


def _count_files(trash: int, name: str) -> int:
    return sum(len(files) for _, _, files, _ in os.fwalk(name, dir_fd=trash, follow_symlinks=False))


def _age_in_days(name: str, today: date) -> int | None:
    if not _DAY.fullmatch(name):
        return None
    try:
        return (today - date.fromisoformat(name)).days
    except ValueError:
        return None


def purge_sweep_trash(root: Path, keep_days: int, today: date) -> dict[str, int]:
    """Delete the sweep trash's day folders at least *keep_days* old; return files removed per folder."""
    purged: dict[str, int] = {}
    try:
        with ExitStack() as stack:
            top = os.open(root, _DIR_FLAGS)
            stack.callback(os.close, top)
            trash = _child_dir(top, SWEEP_TRASH_DIR, stack)
            for name in sorted(os.listdir(trash)):
                age = _age_in_days(name, today)
                if age is None or age < keep_days:
                    continue
                try:
                    count = _count_files(trash, name)
                    shutil.rmtree(name, dir_fd=trash)  # never follows a symlink, refuses one at the top
                except OSError as exc:
                    logger.warning("Could not purge sweep trash folder %s: %s", name, exc)
                    continue
                purged[name] = count
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Could not purge the attachment sweep trash: %s", exc)
    return purged
