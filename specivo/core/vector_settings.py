"""Settings of the vector store's maintenance: how an HNSW index over existing rows is built.

Kept apart from :class:`specivo.core.config.Settings` (as the media tool
settings are) so that the partition code reads only what it needs.

A model's index is built once over the rows already stored: when a backfill
creates a model's storage, or when a lost index is rebuilt. The build runs in
the session that creates it, with ``maintenance_work_mem`` set to
``VECTOR_INDEX_BUILD_MEMORY``; an index whose graph fits in that memory is
built several times faster than one that spills. ``VECTOR_INDEX_BUILD_PARALLEL_WORKERS``
above 0 lets PostgreSQL build with that many extra processes
(``max_parallel_maintenance_workers``, still bounded by the server's
``max_parallel_workers``). A parallel build keeps the graph in a dynamic
shared memory segment of about ``maintenance_work_mem``, which lives in
``/dev/shm``: Docker gives a container 64 MB there by default, so the bundled
``db`` service sets ``shm_size`` (``DB_SHM_SIZE``) and it must stay above
the build memory: a parallel build whose segment does not fit fails (the
backfill that started it fails with it). The defaults, 256 MB and no
workers, fit any container.
"""

from __future__ import annotations

import re
from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

#: A PostgreSQL memory size with a unit, as ``maintenance_work_mem`` takes it (``256MB``, ``1GB``).
_MEMORY = re.compile(r"^[1-9][0-9]{0,6}(kB|MB|GB)$")
#: The smallest build memory accepted: PostgreSQL's own minimum for ``maintenance_work_mem`` is 1 MB,
#: and an HNSW build below this spills to disk at once.
_MIN_MEMORY_KB = 64 * 1024
#: The largest: PostgreSQL's limit for ``maintenance_work_mem`` (2147483647 kB, about 2 TB).
_MAX_MEMORY_KB = 2_147_483_647
_UNIT_KB = {"kB": 1, "MB": 1024, "GB": 1024 * 1024}


class VectorIndexSettings(BaseSettings):
    """How the HNSW index of an embedding model is built over existing rows."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    #: ``maintenance_work_mem`` of the build (transaction-local).
    vector_index_build_memory: str = "256MB"
    #: ``max_parallel_maintenance_workers`` of the build; 0 builds in the session's own process.
    vector_index_build_parallel_workers: int = Field(default=0, ge=0, le=64)

    @field_validator("vector_index_build_memory")
    @classmethod
    def _memory_size(cls, value: str) -> str:
        value = value.strip()
        match = _MEMORY.match(value)
        if match is None:
            raise ValueError("must be a whole number with kB, MB or GB, for example 256MB or 1GB")
        kb = int(value[: -len(match.group(1))]) * _UNIT_KB[match.group(1)]
        if kb < _MIN_MEMORY_KB:
            raise ValueError("must be at least 64MB")
        if kb > _MAX_MEMORY_KB:
            raise ValueError("must be at most 2047GB, PostgreSQL's limit for maintenance_work_mem")
        return value


@lru_cache
def get_vector_index_settings() -> VectorIndexSettings:
    return VectorIndexSettings()
