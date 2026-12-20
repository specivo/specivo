"""The fingerprint of an embedding model: what identifies the files its vectors were made with.

Vectors of two different models (or of one model's old and new files) must
never be ranked against each other. A model row stores the fingerprint of its
files when it is registered (or, for a row from before fingerprints, when the
embeddings worker first starts); files that no longer match are refused for
embedding (:func:`check`), and new files need a new row.

- ``local``: SHA-256 over the name, size and SHA-256 of the ONNX file and of
  the tokenizer (:func:`specivo.services.local_embedder.model_files`). Hashing
  a few hundred MB takes a second or two, so each file's digest is kept per
  process, keyed by its path, size and modification time.
- ``mock`` and any other provider: SHA-256 of the provider, model name and
  size (no files).
"""

from __future__ import annotations

import asyncio
import enum
import hashlib
import logging
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from specivo.models.search import EmbeddingModel

logger = logging.getLogger(__name__)

#: Bytes read per step while hashing a file.
_READ_SIZE = 1 << 20

# (path, size, mtime_ns) -> hex digest of the file's content.
#: Per resolved path: the size, mtime, ctime and inode its digest was computed at, and the digest.
_file_digests: dict[str, tuple[tuple[int, int, int, int], str]] = {}
_digests_lock = threading.Lock()


class FilesState(enum.StrEnum):
    """How a model's files stand against its stored fingerprint."""

    #: The files match (or the row has no fingerprint yet and the files are there).
    OK = "ok"
    #: The files are not there (a local model whose ONNX file or tokenizer is missing).
    MISSING = "missing"
    #: The files are there but are not the ones the vectors were made with.
    CHANGED = "changed"


class FingerprintMismatchError(RuntimeError):
    """A model's files no longer match its fingerprint: embedding with it is refused."""

    code = "embedding_model_files_changed"


def _file_digest(path: Path) -> str:
    """The hex SHA-256 of *path*'s content, cached per path until its size or modification time changes."""
    stat = path.stat()
    key = str(path.resolve())
    with _digests_lock:
        cached = _file_digests.get(key)
    # ctime cannot be set by hand: a same-size copy that keeps the mtime (cp -p, rsync -a) still changes it.
    version = (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino)
    if cached is not None and cached[0] == version:
        return cached[1]
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(_READ_SIZE):
            digest.update(block)
    value = digest.hexdigest()
    with _digests_lock:
        _file_digests[key] = (version, value)
    return value


def compute(provider: str, model_name: str, dimensions: int) -> str | None:
    """The fingerprint of a model with these fields as its files are now; None when its files are missing."""
    outer = hashlib.sha256()
    if provider != "local":
        outer.update(f"{provider}\0{model_name}\0{int(dimensions)}".encode())
        return outer.hexdigest()
    from specivo.services.local_embedder import model_files

    files = model_files(model_name)
    if not all(path.is_file() for path in files):
        return None
    for path in files:
        outer.update(f"{path.name}\0{path.stat().st_size}\0{_file_digest(path)}\0".encode())
    return outer.hexdigest()


def compute_for(model: EmbeddingModel) -> str | None:
    """:func:`compute` for *model*'s provider, name and size."""
    return compute(model.provider, model.model_name, model.dimensions)


def files_state(model: EmbeddingModel) -> FilesState:
    """Whether *model*'s files are there and match its stored fingerprint (a row without one counts as matching)."""
    current = compute_for(model)
    if current is None:
        return FilesState.MISSING
    if model.fingerprint is not None and current != model.fingerprint:
        return FilesState.CHANGED
    return FilesState.OK


async def compute_async(provider: str, model_name: str, dimensions: int) -> str | None:
    """:func:`compute` in a worker thread: hashing a cold file takes seconds and must not block the event loop."""
    return await asyncio.to_thread(compute, provider, model_name, dimensions)


async def files_state_async(model: EmbeddingModel) -> FilesState:
    """:func:`files_state` in a worker thread (see :func:`compute_async`)."""
    return await asyncio.to_thread(files_state, model)


#: Seconds between two warnings about one model's changed files.
_WARN_SECONDS = 60.0
_warned_at: dict[int | None, float] = {}


def warn_changed(model: EmbeddingModel) -> None:
    """Log that *model*'s files changed and it is refused, at most once a minute per model."""
    now = time.monotonic()
    if now - _warned_at.get(model.id, -_WARN_SECONDS) < _WARN_SECONDS:
        return
    _warned_at[model.id] = now
    logger.warning(
        "Embedding model %s is refused: its files are not the ones its vectors were made with "
        "(fingerprint mismatch). Put the old files back, or register the new files as a new model "
        "and replace this one (see 'Replacing the embedding model' in the guide)",
        model.name,
    )


def check(model: EmbeddingModel) -> None:
    """Raise :class:`FingerprintMismatchError` (and warn) when *model*'s files changed; missing files pass."""
    if model.fingerprint is None or model.provider != "local":
        return
    current = compute_for(model)
    if current is not None and current != model.fingerprint:
        warn_changed(model)
        raise FingerprintMismatchError(f"the files of embedding model {model.name} changed")
