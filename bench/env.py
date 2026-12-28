"""Where the bench stack is, and the environment the application code runs with against it.

The bench never takes the application's settings from the shell or ``.env``
(the Makefile exports the dev stack's, and ``.env`` may hold mail, AI or
webhook credentials). Every process that runs application code — this one,
the uvicorn workers, the migrations and the CLI commands — gets an
environment built from an allowlist of plain process variables plus
:func:`app_environment`, and runs in a scratch directory that holds no
``.env``.

The database must be the bench stack's: a local host and a name like
``specivo_bench`` (``BENCH_ALLOW_REMOTE=1`` lifts the host and name rule for
a dedicated benchmark server), never the ``DATABASE_URL`` the shell already
had.
"""

from __future__ import annotations

import os
import re
import secrets
import tempfile
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent
DB_PORT = int(os.environ.get("BENCH_DB_PORT", "5495"))
VALKEY_PORT = int(os.environ.get("BENCH_VALKEY_PORT", "6412"))
APP_PORT = int(os.environ.get("BENCH_APP_PORT", "8495"))
DEFAULT_DATABASE_URL = f"postgresql+asyncpg://specivo:specivo@localhost:{DB_PORT}/specivo_bench"
DATABASE_URL = os.environ.get("BENCH_DATABASE_URL", DEFAULT_DATABASE_URL)
REDIS_URL = os.environ.get("BENCH_REDIS_URL", f"redis://localhost:{VALKEY_PORT}/0")
#: The compose project is fixed (the Makefile pins it with ``-p``), so the container name is known.
COMPOSE_PROJECT = "spv-bench"
DB_SERVICE = "bench-db"
DB_CONTAINER = f"{COMPOSE_PROJECT}-{DB_SERVICE}-1"
#: The ``DATABASE_URL`` the shell had before the bench touched the environment (the dev stack's, usually).
_INHERITED_DATABASE_URL = os.environ.get("DATABASE_URL", "")
#: The Valkey addresses the shell had: the app's own, whose task queue a bench worker must never read.
_INHERITED_REDIS_URLS = frozenset(
    url for url in (os.environ.get("REDIS_URL", ""), os.environ.get("CELERY_BROKER_URL", "")) if url
)
_ALLOW_REMOTE = os.environ.get("BENCH_ALLOW_REMOTE") == "1"
#: One key per run unless BENCH_SECRET_KEY is set; children inherit it, so all workers share it.
_SECRET_KEY = os.environ.get("BENCH_SECRET_KEY") or secrets.token_urlsafe(48)

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_BENCH_NAME = re.compile(r"^specivo_bench(_\w+)?$")
#: Process variables a child keeps from this process; everything else is dropped.
_KEEP = ("PATH", "HOME", "VIRTUAL_ENV", "PYTHONPATH", "LANG", "TMPDIR", "USER", "LOGNAME", "SHELL", "TERM")
#: Directories the application writes to, pointed into the scratch directory.
_DATA_DIRS = ("CUSTOM_THEMES_DIR", "CUSTOM_ERRORS_DIR", "ATTACHMENT_UPLOAD_DIR", "AVATAR_UPLOAD_DIR")


def database_name(url: str) -> str:
    return urlsplit(url).path.lstrip("/")


def check_database_url(url: str, *, inherited: str = "", allow_remote: bool = False) -> None:
    """Refuse a database that may not be the bench's (raises SystemExit)."""
    if inherited and url == inherited:
        raise SystemExit("refusing BENCH_DATABASE_URL: it is the DATABASE_URL of this shell (the app's own database)")
    if allow_remote:
        return
    host = urlsplit(url).hostname or ""
    if host not in _LOCAL_HOSTS:
        raise SystemExit(f"refusing database host {host!r}: the bench runs on a local stack (BENCH_ALLOW_REMOTE=1)")
    if not _BENCH_NAME.match(database_name(url)):
        raise SystemExit(
            f"refusing database {database_name(url)!r}: the bench only runs against specivo_bench[_suffix]"
        )


def check_redis_url(url: str, *, inherited: frozenset[str] = frozenset(), allow_remote: bool = False) -> None:
    """Refuse a Valkey that may not be the bench's (raises SystemExit): the load check runs a task worker on it."""
    server = _server(url)
    if server in {_server(other) for other in inherited}:
        raise SystemExit("refusing BENCH_REDIS_URL: it is the Valkey server of this shell (the app's own)")
    if not allow_remote and server[0] != "localhost":
        raise SystemExit(f"refusing Valkey host {server[0]!r}: the bench runs on a local stack (BENCH_ALLOW_REMOTE=1)")


def _server(url: str) -> tuple[str, int]:
    parts = urlsplit(url)
    host = parts.hostname or ""
    return ("localhost" if host in _LOCAL_HOSTS else host, parts.port or 6379)


def uses_default_database() -> bool:
    """True when the database is the bench compose stack's (the one ``--cold restart`` may restart)."""
    return DATABASE_URL == DEFAULT_DATABASE_URL


@cache
def work_dir() -> Path:
    """A scratch directory to run application code in: no ``.env``, and room for the data directories.

    ``specivo/static`` is linked in, because the app mounts it by a relative path.
    """
    root = Path(tempfile.mkdtemp(prefix="spv-bench-"))
    (root / "specivo").mkdir()
    (root / "specivo" / "static").symlink_to(REPO_ROOT / "specivo" / "static")
    for name in _DATA_DIRS:
        (root / "data" / name.lower()).mkdir(parents=True)
    return root


def app_environment() -> dict[str, str]:
    """The settings the application reads, pointed at the bench stack, with every outbound channel off."""
    check_database_url(DATABASE_URL, inherited=_INHERITED_DATABASE_URL, allow_remote=_ALLOW_REMOTE)
    check_redis_url(REDIS_URL, inherited=_INHERITED_REDIS_URLS, allow_remote=_ALLOW_REMOTE)
    data = work_dir() / "data"
    return {
        "DATABASE_URL": DATABASE_URL,
        "REDIS_URL": REDIS_URL,
        "CELERY_BROKER_URL": REDIS_URL,
        "SECRET_KEY": _SECRET_KEY,
        "APP_URL": f"http://127.0.0.1:{APP_PORT}",
        # No query embedding cache: every semantic search embeds (the bench supplies a fixed vector).
        "SEARCH_QUERY_EMBEDDING_CACHE_SECONDS": "0",
        "DEBUG": "false",
        # Mail goes nowhere (the discard port on loopback, no credentials).
        "SMTP_HOST": "127.0.0.1",
        "SMTP_PORT": "9",
        "SMTP_USER": "",
        "SMTP_PASSWORD": "",
        **{name: str(data / name.lower()) for name in _DATA_DIRS},
    }


def child_environment(**extra: str) -> dict[str, str]:
    """The whole environment of a process that runs application code: the allowlist plus the app settings."""
    kept = {k: v for k, v in os.environ.items() if k in _KEEP or k.startswith("LC_")}
    # The repository first on the path: the scratch directory's `specivo/static` link must not shadow the package.
    return {**kept, "PYTHONPATH": str(REPO_ROOT), **app_environment(), **extra}


def apply() -> dict[str, str]:
    """Make this process run like a child: only :func:`child_environment`, in :func:`work_dir`."""
    env = child_environment()
    os.environ.clear()
    os.environ.update(env)
    os.chdir(work_dir())
    return env
