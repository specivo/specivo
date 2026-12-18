"""Where the bench stack is, and the environment the application code needs to run against it.

The bench never reads ``DATABASE_URL`` from the shell or ``.env`` (the
Makefile exports the dev stack's): it always points the application at
``BENCH_DATABASE_URL``, by default the ``spv-bench`` compose stack, and
refuses a database whose name does not contain ``bench``.
"""

from __future__ import annotations

import os
from urllib.parse import urlsplit

DB_PORT = int(os.environ.get("BENCH_DB_PORT", "5495"))
VALKEY_PORT = int(os.environ.get("BENCH_VALKEY_PORT", "6412"))
APP_PORT = int(os.environ.get("BENCH_APP_PORT", "8495"))
DATABASE_URL = os.environ.get(
    "BENCH_DATABASE_URL", f"postgresql+asyncpg://specivo:specivo@localhost:{DB_PORT}/specivo_bench"
)
REDIS_URL = os.environ.get("BENCH_REDIS_URL", f"redis://localhost:{VALKEY_PORT}/0")
#: The compose project and the database container, for the cold runs (a restart empties shared buffers).
COMPOSE_PROJECT = os.environ.get("BENCH_COMPOSE_PROJECT", "spv-bench")
DB_CONTAINER = os.environ.get("BENCH_DB_CONTAINER", f"{COMPOSE_PROJECT}-db-1")
#: A key for the bench only: tokens it signs open nothing but the bench database.
_SECRET_KEY = "bench-only-secret-key-never-used-outside-the-bench-stack"  # noqa: S105


def database_name(url: str) -> str:
    return urlsplit(url).path.lstrip("/")


def app_environment() -> dict[str, str]:
    """The variables the application reads, pointed at the bench stack."""
    if "bench" not in database_name(DATABASE_URL):
        raise SystemExit(
            f"refusing database {database_name(DATABASE_URL)!r}: the bench only runs against a database "
            "whose name contains 'bench' (set BENCH_DATABASE_URL)"
        )
    return {
        "DATABASE_URL": DATABASE_URL,
        "REDIS_URL": REDIS_URL,
        "SECRET_KEY": os.environ.get("BENCH_SECRET_KEY", _SECRET_KEY),
        # No query embedding cache: every semantic search embeds (the bench supplies a fixed vector).
        "SEARCH_QUERY_EMBEDDING_CACHE_SECONDS": "0",
        "DEBUG": "false",
    }


def apply() -> dict[str, str]:
    """Put :func:`app_environment` into this process's environment (overriding the shell's) and return it."""
    env = app_environment()
    os.environ.update(env)
    return env
