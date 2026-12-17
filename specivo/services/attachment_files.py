"""Unlink managed attachment files without following storage subdirectory symlinks."""

from __future__ import annotations

import logging
import os
import stat
from contextlib import ExitStack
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
