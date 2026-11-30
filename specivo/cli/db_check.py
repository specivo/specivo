"""Check a database before Specivo uses it: PostgreSQL major, extensions, privileges.

The container entrypoint runs it before the migrations; an administrator can
run it against a new database before switching to it.

Usage:
    python -m specivo.cli.db_check                               # DATABASE_URL from the settings
    python -m specivo.cli.db_check --database-url postgresql://user:pass@host/db

Exit codes: 0 the database can be used (warnings included), 1 it cannot,
2 the check could not run (invalid URL, no connection).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from specivo.core.config import DatabaseUrlError, normalize_database_url
from specivo.services.db_preflight import PreflightReport, run_preflight

logger = logging.getLogger("specivo.db_check")

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_NO_CONNECTION = 2


def _async_url(url: str) -> str:
    """Any ``postgresql[+driver]://`` URL, as the app would connect with it (asyncpg, ``ssl=``)."""
    make_url(url)  # an invalid URL raises here, before anything else reads it
    return normalize_database_url(url)


def _safe(url: str) -> str:
    return make_url(url).render_as_string(hide_password=True)


async def check(url: str) -> PreflightReport:
    """Run the check against *url* (an async SQLAlchemy URL)."""
    engine = create_async_engine(url, pool_pre_ping=False)
    try:
        async with engine.connect() as conn:
            return await run_preflight(conn, try_create=True)
    finally:
        await engine.dispose()


def report_lines(report: PreflightReport) -> list[tuple[int, str]]:
    """The log lines for *report*: (level, text)."""
    if report.pgvector_version:
        pgvector = f"pgvector {report.pgvector_version}"
    elif report.pgvector_available_version:
        pgvector = f"pgvector {report.pgvector_available_version} available, not installed"
    else:
        pgvector = "pgvector not available"
    lines: list[tuple[int, str]] = [
        (logging.INFO, f"PostgreSQL {report.pg_version}, {pgvector} (role {report.facts.role})")
    ]
    lines += [(logging.WARNING, f"WARNING: {f.message}") for f in report.warnings]
    lines += [(logging.ERROR, f"ERROR: {f.message}") for f in report.errors]
    if report.ok:
        lines.append((logging.INFO, "Database check passed."))
    else:
        lines.append((logging.ERROR, "Database check failed: Specivo cannot use this database."))
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m specivo.cli.db_check",
        description="Check that a PostgreSQL database can run Specivo (version, extensions, privileges).",
    )
    parser.add_argument(
        "--database-url",
        help="Database to check (default: DATABASE_URL from the settings). postgresql:// URLs are accepted.",
    )
    args = parser.parse_args(argv)
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)

    if args.database_url:
        raw = args.database_url
    else:
        from pydantic import ValidationError

        from specivo.core.config import get_settings

        try:
            raw = get_settings().database_url
        except ValidationError as exc:  # hide_input_in_errors: the messages never hold the values
            logger.error("ERROR: the settings are not valid: %s", "; ".join(str(e["msg"]) for e in exc.errors()))
            return EXIT_NO_CONNECTION
    try:
        url = _async_url(raw)
    except DatabaseUrlError as exc:  # TLS options asyncpg cannot take; the message never holds the URL
        logger.error("ERROR: %s", exc)
        return EXIT_NO_CONNECTION
    except Exception:  # noqa: BLE001 - never echo the URL: it holds the password
        logger.error("ERROR: the database URL is not valid.")
        return EXIT_NO_CONNECTION

    logger.info("Checking the database at %s...", _safe(url))
    try:
        report = asyncio.run(check(url))
    except Exception as exc:  # noqa: BLE001 - no connection, bad password, unknown database, or a failed query
        logger.error("ERROR: cannot check the database: %s", exc)
        return EXIT_NO_CONNECTION

    for level, line in report_lines(report):
        logger.log(level, line)
    return EXIT_OK if report.ok else EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
