"""The database check judges server facts: each refusal, each warning, and the messages."""

from __future__ import annotations

from dataclasses import replace

import pytest

from specivo.core.postgres_support import (
    MAX_TESTED_PG_MAJOR,
    MIN_SUPPORTED_PG_MAJOR,
    MIN_TESTED_PG_MAJOR,
    REQUIRED_EXTENSIONS,
    format_version,
    major_from_version_num,
    parse_version,
    pgvector_supported,
)
from specivo.services.db_preflight import (
    DatabaseFacts,
    ExtensionFacts,
    FindingCode,
    Severity,
    evaluate,
)

pytestmark = pytest.mark.unit


def _installed() -> dict[str, ExtensionFacts]:
    versions = {"vector": "0.8.1", "pg_trgm": "1.6", "btree_gist": "1.8", "ltree": "1.3"}
    return {n: ExtensionFacts(name=n, installed_version=v, available_version=v) for n, v in versions.items()}


def _facts(major: int = 18, **extensions: ExtensionFacts) -> DatabaseFacts:
    exts = _installed()
    exts.update(extensions)
    return DatabaseFacts(
        server_version=f"{major}.4", server_version_num=major * 10000 + 4, role="specivo", extensions=exts
    )


def _codes(facts: DatabaseFacts) -> list[tuple[Severity, FindingCode]]:
    return [(f.severity, f.code) for f in evaluate(facts).findings]


# --- the supported range ------------------------------------------------------


def test_range_constants_are_consistent():
    assert MIN_SUPPORTED_PG_MAJOR == 18
    assert MIN_SUPPORTED_PG_MAJOR <= MIN_TESTED_PG_MAJOR <= MAX_TESTED_PG_MAJOR
    assert set(REQUIRED_EXTENSIONS) == {"vector", "pg_trgm", "btree_gist", "ltree"}


@pytest.mark.parametrize(
    ("text", "expected"),
    [("0.8.1", (0, 8, 1)), ("0.8", (0, 8)), ("0.7.4", (0, 7, 4)), ("18beta1", (18,)), ("1.6", (1, 6))],
)
def test_parse_version(text: str, expected: tuple[int, ...]):
    assert parse_version(text) == expected


def test_version_helpers():
    assert major_from_version_num(190000) == 19
    assert major_from_version_num(150012) == 15
    assert format_version((0, 8)) == "0.8"
    assert pgvector_supported("0.8.0")
    assert pgvector_supported("0.10.0")
    assert not pgvector_supported("0.7.4")


# --- the server major ---------------------------------------------------------


@pytest.mark.parametrize("major", [MIN_TESTED_PG_MAJOR, MAX_TESTED_PG_MAJOR])
def test_tested_major_passes_without_findings(major: int):
    report = evaluate(_facts(major))
    assert report.ok
    assert report.findings == ()
    assert report.pgvector_version == "0.8.1"


@pytest.mark.parametrize("major", [14, 15, 16, 17])
def test_major_below_minimum_is_refused(major: int):
    report = evaluate(_facts(major))
    assert not report.ok
    assert _codes(_facts(major)) == [(Severity.ERROR, FindingCode.PG_UNSUPPORTED)]
    message = report.errors[0].message
    assert f"PostgreSQL {major}.4 is not supported" in message
    assert "dump and restore" in message
    assert "#postgresql-version" in message


def test_untested_older_major_warns_and_passes(monkeypatch: pytest.MonkeyPatch):
    # Supported and tested start at the same major today; the warning is for when the tested range moves on.
    from specivo.services import db_preflight

    monkeypatch.setattr(db_preflight, "MIN_TESTED_PG_MAJOR", MAX_TESTED_PG_MAJOR)
    major = MAX_TESTED_PG_MAJOR - 1
    report = evaluate(_facts(major))
    assert report.ok
    assert _codes(_facts(major)) == [(Severity.WARNING, FindingCode.PG_OLDER_THAN_TESTED)]
    assert "may work" in report.warnings[0].message


def test_newer_major_warns_and_passes():
    report = evaluate(_facts(MAX_TESTED_PG_MAJOR + 1))
    assert report.ok
    assert _codes(_facts(MAX_TESTED_PG_MAJOR + 1)) == [(Severity.WARNING, FindingCode.PG_NEWER_THAN_TESTED)]
    assert "newer than" in report.warnings[0].message


# --- extensions ---------------------------------------------------------------


@pytest.mark.parametrize("name", REQUIRED_EXTENSIONS)
def test_extension_the_server_does_not_provide_is_refused(name: str):
    facts = _facts(**{name: ExtensionFacts(name=name)})
    report = evaluate(facts)
    assert _codes(facts) == [(Severity.ERROR, FindingCode.EXTENSION_UNAVAILABLE)]
    message = report.errors[0].message
    assert f"The {name} extension is not installed" in message
    assert "Install it on the server" in message
    assert "#external-database-and-redis" in message


@pytest.mark.parametrize("name", ["pg_trgm", "btree_gist", "ltree", "vector"])
def test_extension_the_role_cannot_create_is_refused(name: str):
    error = f'permission denied to create extension "{name}"'
    facts = _facts(**{name: ExtensionFacts(name=name, available_version="1.0", create_tried=True, create_error=error)})
    report = evaluate(facts)
    assert _codes(facts) == [(Severity.ERROR, FindingCode.EXTENSION_CANNOT_CREATE)]
    message = report.errors[0].message
    assert "role specivo cannot create it" in message
    assert error in message
    assert f'CREATE EXTENSION "{name}"' in message


@pytest.mark.parametrize("name", REQUIRED_EXTENSIONS)
def test_extension_the_role_can_create_passes(name: str):
    version = "0.8.1" if name == "vector" else "1.0"
    facts = _facts(
        **{name: ExtensionFacts(name=name, available_version=version, create_tried=True, created_version=version)}
    )
    report = evaluate(facts)
    assert report.ok
    assert report.findings == ()


def test_missing_extension_without_a_trial_is_reported_missing():
    """The dashboard reads only; a missing extension there points at the CLI check."""
    facts = _facts(pg_trgm=ExtensionFacts(name="pg_trgm", available_version="1.6"))
    report = evaluate(facts)
    assert _codes(facts) == [(Severity.ERROR, FindingCode.EXTENSION_MISSING)]
    assert "specivo.cli.db_check" in report.errors[0].message


def test_installed_pgvector_older_than_minimum_is_refused():
    facts = _facts(vector=ExtensionFacts(name="vector", installed_version="0.7.4", available_version="0.8.1"))
    report = evaluate(facts)
    assert _codes(facts) == [(Severity.ERROR, FindingCode.PGVECTOR_TOO_OLD)]
    message = report.errors[0].message
    assert "pgvector 0.7.4 is installed" in message
    assert "ALTER EXTENSION vector UPDATE" in message
    assert report.pgvector_version == "0.7.4"


def test_server_offering_only_an_old_pgvector_is_refused():
    facts = _facts(vector=ExtensionFacts(name="vector", available_version="0.7.4"))
    report = evaluate(facts)
    assert _codes(facts) == [(Severity.ERROR, FindingCode.PGVECTOR_AVAILABLE_TOO_OLD)]
    assert "provides pgvector 0.7.4; Specivo needs 0.8 or later" in report.errors[0].message


def test_all_problems_are_reported_together():
    facts = _facts(
        14,
        vector=ExtensionFacts(name="vector"),
        btree_gist=ExtensionFacts(name="btree_gist", available_version="1.7", create_tried=True, create_error="no"),
    )
    assert _codes(facts) == [
        (Severity.ERROR, FindingCode.PG_UNSUPPORTED),
        (Severity.ERROR, FindingCode.EXTENSION_UNAVAILABLE),
        (Severity.ERROR, FindingCode.EXTENSION_CANNOT_CREATE),
    ]
    assert evaluate(facts).pgvector_version is None


def test_messages_are_translated(monkeypatch: pytest.MonkeyPatch):
    """Messages go through gettext in the active locale."""
    import specivo.services.db_preflight as mod

    monkeypatch.setattr(mod, "_", lambda s: "[th] " + s)
    report = evaluate(replace(_facts(), server_version="20.0", server_version_num=200000))
    assert report.warnings[0].message.startswith("[th] PostgreSQL 20.0")


class _DriverError(Exception):
    def __init__(self, message: str, sqlstate: str, hint: str | None = None):
        super().__init__(message)
        self.sqlstate = sqlstate
        self.hint = hint


def _dbapi_error(message: str, sqlstate: str, hint: str | None = None):
    from sqlalchemy.exc import DBAPIError

    orig = Exception(f"<class 'asyncpg.exceptions.Whatever'>: {message}")
    orig.__cause__ = _DriverError(message, sqlstate, hint)
    return DBAPIError("CREATE EXTENSION", None, orig)


def test_server_error_keeps_the_hint():
    from specivo.services.db_preflight import _server_error

    exc = _dbapi_error('permission denied to create extension "vector"', "42501", "Must be superuser to create it.")
    assert _server_error(exc) == (
        "42501",
        'permission denied to create extension "vector". Must be superuser to create it.',
    )


def test_server_error_with_an_empty_message_falls_back_to_the_sqlstate():
    from specivo.services.db_preflight import _server_error

    exc = _dbapi_error("", "42501")
    assert _server_error(exc) == ("42501", "42501")
