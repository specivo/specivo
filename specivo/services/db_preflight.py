"""Check the database Specivo connects to: PostgreSQL major, extensions, privileges.

Runs before the migrations (``python -m specivo.cli.db_check``, called by the
container entrypoint) and on the admin dashboard. Two steps:

1. :func:`inspect_database` reads the facts from the server. With
   ``try_create=True`` it also creates each missing extension inside a
   transaction that is always rolled back: that is the one test that answers
   "can the migration role create it" the way the server does, whatever
   mix of superuser, trusted extensions, database privileges or cloud-specific
   roles applies.
2. :func:`evaluate` turns the facts into findings (pure, so tests fake the
   facts). An ``error`` finding stops the start; a ``warning`` does not.

The supported range lives in :mod:`specivo.core.postgres_support`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from specivo.core.i18n import gettext as _
from specivo.core.postgres_support import (
    GUIDE_DATABASE_CHECK_URL,
    GUIDE_EXTERNAL_DB_URL,
    GUIDE_PG_VERSION_URL,
    MAX_TESTED_PG_MAJOR,
    MIN_PGVECTOR_VERSION,
    MIN_SUPPORTED_PG_MAJOR,
    MIN_TESTED_PG_MAJOR,
    REQUIRED_EXTENSIONS,
    format_version,
    major_from_version_num,
    pgvector_supported,
)


class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"


class FindingCode(StrEnum):
    PG_UNSUPPORTED = "pg_unsupported"
    PG_OLDER_THAN_TESTED = "pg_older_than_tested"
    PG_NEWER_THAN_TESTED = "pg_newer_than_tested"
    EXTENSION_UNAVAILABLE = "extension_unavailable"
    EXTENSION_MISSING = "extension_missing"
    EXTENSION_CANNOT_CREATE = "extension_cannot_create"
    PGVECTOR_TOO_OLD = "pgvector_too_old"
    PGVECTOR_AVAILABLE_TOO_OLD = "pgvector_available_too_old"


@dataclass(frozen=True)
class ExtensionFacts:
    """What the server says about one required extension."""

    name: str
    installed_version: str | None = None
    available_version: str | None = None
    create_tried: bool = False
    create_error: str | None = None
    created_version: str | None = None


@dataclass(frozen=True)
class DatabaseFacts:
    server_version: str
    server_version_num: int
    role: str
    extensions: dict[str, ExtensionFacts] = field(default_factory=dict)

    @property
    def major(self) -> int:
        return major_from_version_num(self.server_version_num)


@dataclass(frozen=True)
class Finding:
    severity: Severity
    code: FindingCode
    params: dict[str, Any] = field(default_factory=dict)

    @property
    def message(self) -> str:
        """The message in the active locale; it names the fix and the guide page."""
        return describe(self)


@dataclass(frozen=True)
class PreflightReport:
    facts: DatabaseFacts
    findings: tuple[Finding, ...]

    @property
    def ok(self) -> bool:
        """No finding stops the start (warnings are fine)."""
        return not self.errors

    @property
    def errors(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity is Severity.ERROR)

    @property
    def warnings(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.severity is Severity.WARNING)

    @property
    def pg_version(self) -> str:
        return self.facts.server_version

    @property
    def pgvector_version(self) -> str | None:
        """The installed pgvector, else None."""
        ext = self.facts.extensions.get("vector")
        return ext.installed_version if ext else None

    @property
    def pgvector_available_version(self) -> str | None:
        """The pgvector the migrations would install when it is not installed yet, else None."""
        ext = self.facts.extensions.get("vector")
        if ext is None or ext.installed_version is not None:
            return None
        return ext.created_version or ext.available_version


# ---------------------------------------------------------------------------
# Reading the facts
# ---------------------------------------------------------------------------


_ASYNCPG_PREFIX = re.compile(r"^<class '[^']+'>:\s*")


# Another process created the extension while the trial waited for it
# (unique_violation on pg_extension, duplicate_object).
_ALREADY_CREATED = frozenset({"23505", "42710"})


def _server_error(exc: DBAPIError) -> tuple[str | None, str]:
    """(SQLSTATE, the server's own text plus its hint), without the driver's class name."""
    orig = exc.orig
    driver_exc = getattr(orig, "__cause__", None) or orig
    sqlstate = getattr(driver_exc, "sqlstate", None) or getattr(orig, "sqlstate", None)
    message = str(orig) if orig is not None else str(exc)
    lines = _ASYNCPG_PREFIX.sub("", message).strip().splitlines()
    text_ = lines[0] if lines else (sqlstate or type(driver_exc).__name__)
    hint = getattr(driver_exc, "hint", None)
    if hint:
        text_ = f"{text_}. {hint}"
    return sqlstate, text_


async def inspect_database(conn: AsyncConnection, *, try_create: bool = False) -> DatabaseFacts:
    """Read the server version, the role and the state of each required extension.

    With ``try_create``, each missing extension the server provides is created
    in a savepoint and rolled back, so the check leaves nothing behind.
    """
    row = (
        await conn.execute(
            text("SELECT current_setting('server_version_num')::int, current_setting('server_version'), current_user")
        )
    ).one()
    version_num, version, role = int(row[0]), str(row[1]).split()[0], str(row[2])

    names = list(REQUIRED_EXTENSIONS)
    installed: dict[str, str] = dict(
        (
            await conn.execute(
                text("SELECT extname, extversion FROM pg_extension WHERE extname IN :names").bindparams(
                    bindparam("names", expanding=True)
                ),
                {"names": names},
            )
        ).all()
    )
    available: dict[str, str] = dict(
        (
            await conn.execute(
                text("SELECT name, default_version FROM pg_available_extensions WHERE name IN :names").bindparams(
                    bindparam("names", expanding=True)
                ),
                {"names": names},
            )
        ).all()
    )

    extensions: dict[str, ExtensionFacts] = {}
    to_try: list[str] = []
    for name in names:
        extensions[name] = ExtensionFacts(
            name=name, installed_version=installed.get(name), available_version=available.get(name)
        )
        if try_create and name not in installed and name in available:
            to_try.append(name)

    if to_try:
        # A savepoint when the caller's transaction is open (the SELECTs above
        # opened one), so only the trial is undone, never the caller's work.
        trans = await conn.begin_nested() if conn.in_transaction() else await conn.begin()
        try:
            for name in to_try:
                savepoint = await conn.begin_nested()
                error: str | None = None
                created: str | None = None
                try:
                    # Names come from REQUIRED_EXTENSIONS, never from input.
                    await conn.execute(text(f'CREATE EXTENSION "{name}"'))
                    created = await conn.scalar(
                        text("SELECT extversion FROM pg_extension WHERE extname = :name"), {"name": name}
                    )
                except DBAPIError as exc:
                    sqlstate, error = _server_error(exc)
                    if sqlstate in _ALREADY_CREATED:
                        error = None
                finally:
                    await savepoint.rollback()
                extensions[name] = ExtensionFacts(
                    name=name,
                    available_version=available.get(name),
                    create_tried=True,
                    create_error=error,
                    created_version=created,
                )
        finally:
            await trans.rollback()

    return DatabaseFacts(server_version=version, server_version_num=version_num, role=role, extensions=extensions)


# ---------------------------------------------------------------------------
# Judging them
# ---------------------------------------------------------------------------


def _version_findings(facts: DatabaseFacts) -> list[Finding]:
    major = facts.major
    params = {
        "found": facts.server_version,
        "min_supported": MIN_SUPPORTED_PG_MAJOR,
        "min_tested": MIN_TESTED_PG_MAJOR,
        "max_tested": MAX_TESTED_PG_MAJOR,
    }
    if major < MIN_SUPPORTED_PG_MAJOR:
        return [Finding(Severity.ERROR, FindingCode.PG_UNSUPPORTED, params)]
    if major < MIN_TESTED_PG_MAJOR:
        return [Finding(Severity.WARNING, FindingCode.PG_OLDER_THAN_TESTED, params)]
    if major > MAX_TESTED_PG_MAJOR:
        return [Finding(Severity.WARNING, FindingCode.PG_NEWER_THAN_TESTED, params)]
    return []


def _extension_findings(facts: DatabaseFacts) -> list[Finding]:
    findings: list[Finding] = []
    minimum = format_version(MIN_PGVECTOR_VERSION)
    for name in REQUIRED_EXTENSIONS:
        ext = facts.extensions.get(name) or ExtensionFacts(name=name)
        params: dict[str, Any] = {"extension": name, "role": facts.role, "minimum": minimum}
        if ext.installed_version is not None:
            if name == "vector" and not pgvector_supported(ext.installed_version):
                params["found"] = ext.installed_version
                findings.append(Finding(Severity.ERROR, FindingCode.PGVECTOR_TOO_OLD, params))
            continue
        if ext.available_version is None:
            findings.append(Finding(Severity.ERROR, FindingCode.EXTENSION_UNAVAILABLE, params))
            continue
        if name == "vector" and not pgvector_supported(ext.available_version):
            params["found"] = ext.available_version
            findings.append(Finding(Severity.ERROR, FindingCode.PGVECTOR_AVAILABLE_TOO_OLD, params))
            continue
        if not ext.create_tried:
            findings.append(Finding(Severity.ERROR, FindingCode.EXTENSION_MISSING, params))
        elif ext.create_error is not None:
            params["error"] = ext.create_error
            findings.append(Finding(Severity.ERROR, FindingCode.EXTENSION_CANNOT_CREATE, params))
    return findings


def evaluate(facts: DatabaseFacts) -> PreflightReport:
    """Judge *facts* against the supported range."""
    return PreflightReport(facts=facts, findings=tuple(_version_findings(facts) + _extension_findings(facts)))


async def run_preflight(conn: AsyncConnection, *, try_create: bool = False) -> PreflightReport:
    """Inspect and evaluate in one call; only the CLI check passes ``try_create=True``."""
    return evaluate(await inspect_database(conn, try_create=try_create))


def _extension_hint(name: str) -> str:
    if name == "vector":
        return _(
            "pgvector {minimum} or later is a separate package (for example the pgvector/pgvector images, "
            "or postgresql-NN-pgvector)"
        ).format(minimum=format_version(MIN_PGVECTOR_VERSION))
    return _("{extension} ships with PostgreSQL (the contrib package on some systems)").format(extension=name)


def describe(finding: Finding) -> str:
    """The message for *finding* in the active locale."""
    p = finding.params
    match finding.code:
        case FindingCode.PG_UNSUPPORTED:
            return _(
                "PostgreSQL {found} is not supported: Specivo needs PostgreSQL {min_supported} or later, and is "
                "tested on {min_tested} and {max_tested}. Move the database to PostgreSQL {min_tested} with a dump "
                "and restore, then start again. See {url}"
            ).format(url=GUIDE_PG_VERSION_URL, **p)
        case FindingCode.PG_OLDER_THAN_TESTED:
            return _(
                "PostgreSQL {found} is not tested: Specivo is tested on {min_tested} and {max_tested}. "
                "It may work; move to PostgreSQL {min_tested} when you can. See {url}"
            ).format(url=GUIDE_PG_VERSION_URL, **p)
        case FindingCode.PG_NEWER_THAN_TESTED:
            return _(
                "PostgreSQL {found} is newer than the majors Specivo is tested on ({min_tested} and {max_tested}). "
                "Specivo starts, but report any problem you see. See {url}"
            ).format(url=GUIDE_PG_VERSION_URL, **p)
        case FindingCode.EXTENSION_UNAVAILABLE:
            return _(
                "The {extension} extension is not installed and the database server does not provide it. "
                "Install it on the server ({hint}), then start again. See {url}"
            ).format(hint=_extension_hint(p["extension"]), url=GUIDE_EXTERNAL_DB_URL, **p)
        case FindingCode.EXTENSION_MISSING:
            return _(
                "The {extension} extension is not installed. Run the database check "
                "(python -m specivo.cli.db_check) to see why. See {url}"
            ).format(url=GUIDE_DATABASE_CHECK_URL, **p)
        case FindingCode.EXTENSION_CANNOT_CREATE:
            return _(
                "The {extension} extension is not installed and the database role {role} cannot create it "
                '({error}). Create it once as a superuser (CREATE EXTENSION "{extension}";), or give the role '
                "CREATE on the database if the extension is trusted, then start again. See {url}"
            ).format(url=GUIDE_EXTERNAL_DB_URL, **p)
        case FindingCode.PGVECTOR_TOO_OLD:
            return _(
                "pgvector {found} is installed; Specivo needs {minimum} or later. Install a newer pgvector on the "
                "server, then run ALTER EXTENSION vector UPDATE; as a superuser or the extension's owner. See {url}"
            ).format(url=GUIDE_EXTERNAL_DB_URL, **p)
        case FindingCode.PGVECTOR_AVAILABLE_TOO_OLD:
            return _(
                "The database server provides pgvector {found}; Specivo needs {minimum} or later. Install a newer "
                "pgvector on the server, then start again. See {url}"
            ).format(url=GUIDE_EXTERNAL_DB_URL, **p)
    raise ValueError(f"unknown finding code {finding.code!r}")  # pragma: no cover
