"""The PostgreSQL and pgvector versions Specivo supports, in one place.

Standard library only, so scripts that run before the app is configured
(``python -I``) can import it too.

- Below :data:`MIN_SUPPORTED_PG_MAJOR` Specivo does not start. The schema
  needs PostgreSQL 15 (``NULLS NOT DISTINCT`` unique constraints), and the
  read paths need 18: the audit log's reads of a stretch of time are served
  by a B-tree skip scan or the time B-tree, with no BRIN index to fall back on.
- :data:`MIN_TESTED_PG_MAJOR` to :data:`MAX_TESTED_PG_MAJOR` is what the test
  suite and CI run on: the current and the previous major.
- Majors between the two minimums, and above the tested maximum, may work but
  are not tested.

The database check (:mod:`specivo.services.db_preflight`) applies these.
"""

from __future__ import annotations

import re

MIN_SUPPORTED_PG_MAJOR = 18
MIN_TESTED_PG_MAJOR = 18
MAX_TESTED_PG_MAJOR = 19

# pgvector 0.8 added iterative index scans, which semantic search relies on.
MIN_PGVECTOR_VERSION: tuple[int, ...] = (0, 8)

# Extensions the migrations create. Order is the order they are reported in.
REQUIRED_EXTENSIONS: tuple[str, ...] = ("vector", "pg_trgm", "btree_gist", "ltree")

_GUIDE = "https://specivo.io/docs/specivo/install/configuration/"
GUIDE_DATABASE_CHECK_URL = _GUIDE + "#database-check"
GUIDE_PG_VERSION_URL = _GUIDE + "#postgresql-version"
GUIDE_EXTERNAL_DB_URL = _GUIDE + "#external-database-and-redis"
GUIDE_DATABASE_TLS_URL = _GUIDE + "#database-tls"


def tested_majors() -> range:
    """The majors the test suite runs on."""
    return range(MIN_TESTED_PG_MAJOR, MAX_TESTED_PG_MAJOR + 1)


def major_from_version_num(version_num: int) -> int:
    """The major of a ``server_version_num`` value (``180004`` is 18)."""
    return version_num // 10000


def parse_version(text: str) -> tuple[int, ...]:
    """``"0.8.1"`` as ``(0, 8, 1)``; stops at the first part that is not a number (``"18beta1"`` is ``(18,)``)."""
    parts: list[int] = []
    for part in text.strip().split("."):
        match = re.match(r"\d+", part)
        if not match:
            break
        parts.append(int(match.group()))
        if match.end() != len(part):
            break
    return tuple(parts)


def format_version(version: tuple[int, ...]) -> str:
    """``(0, 8)`` as ``"0.8"``."""
    return ".".join(str(p) for p in version)


def pgvector_supported(version: str) -> bool:
    """Whether a pgvector ``extversion`` is new enough."""
    return parse_version(version) >= MIN_PGVECTOR_VERSION
