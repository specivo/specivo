"""``python -m specivo.cli.db_check``: exit codes and output, with the server faked."""

from __future__ import annotations

import logging

import pytest

from specivo.cli import db_check
from specivo.services.db_preflight import DatabaseFacts, ExtensionFacts, PreflightReport, evaluate

pytestmark = pytest.mark.unit

URL = "postgresql://specivo:s3cret-pass@db.example.com:5432/specivo"


def _report(major: int = 18, vector: ExtensionFacts | None = None) -> PreflightReport:
    exts = {
        n: ExtensionFacts(name=n, installed_version="1.0", available_version="1.0")
        for n in ("pg_trgm", "btree_gist", "ltree")
    }
    exts["vector"] = vector or ExtensionFacts(name="vector", installed_version="0.8.1", available_version="0.8.1")
    return evaluate(
        DatabaseFacts(server_version=f"{major}.2", server_version_num=major * 10000 + 2, role="app", extensions=exts)
    )


def _fake_check(report: PreflightReport | Exception, seen: list[str]):
    async def fake(url: str) -> PreflightReport:
        seen.append(url)
        if isinstance(report, Exception):
            raise report
        return report

    return fake


def _run(monkeypatch, caplog, report) -> tuple[int, list[str], str]:
    seen: list[str] = []
    monkeypatch.setattr(db_check, "check", _fake_check(report, seen))
    with caplog.at_level(logging.INFO, logger="specivo.db_check"):
        code = db_check.main(["--database-url", URL])
    return code, seen, caplog.text


def test_supported_database_exits_zero(monkeypatch, caplog):
    code, seen, out = _run(monkeypatch, caplog, _report())
    assert code == db_check.EXIT_OK == 0
    assert seen == ["postgresql+asyncpg://specivo:s3cret-pass@db.example.com:5432/specivo"]
    assert "PostgreSQL 18.2, pgvector 0.8.1 (role app)" in out
    assert "Database check passed." in out
    assert "s3cret-pass" not in out


@pytest.mark.parametrize("major", [20])  # newer than tested; nothing older than 18 is accepted
def test_untested_major_warns_and_exits_zero(monkeypatch, caplog, major: int):
    code, _, out = _run(monkeypatch, caplog, _report(major))
    assert code == 0
    assert "WARNING: PostgreSQL" in out
    assert "Database check passed." in out


@pytest.mark.parametrize("major", [14, 17])
def test_refused_database_exits_one(monkeypatch, caplog, major: int):
    code, _, out = _run(monkeypatch, caplog, _report(major))
    assert code == db_check.EXIT_REFUSED == 1
    assert f"ERROR: PostgreSQL {major}.2 is not supported" in out
    assert "Database check failed" in out


def test_missing_extension_exits_one(monkeypatch, caplog):
    code, _, out = _run(monkeypatch, caplog, _report(vector=ExtensionFacts(name="vector")))
    assert code == 1
    assert "pgvector not available" in out
    assert "ERROR: The vector extension is not installed" in out


def test_no_connection_exits_two(monkeypatch, caplog):
    code, _, out = _run(monkeypatch, caplog, ConnectionRefusedError("connection refused"))
    assert code == db_check.EXIT_NO_CONNECTION == 2
    assert "cannot check the database: connection refused" in out


def test_async_url_keeps_an_asyncpg_url():
    url = "postgresql+asyncpg://a:b@h:1/d"
    assert db_check._async_url(url) == url


def test_pgvector_available_but_not_installed_is_shown_as_such(monkeypatch, caplog):
    vector = ExtensionFacts(name="vector", available_version="0.8.1", create_tried=True, created_version="0.8.1")
    code, _, out = _run(monkeypatch, caplog, _report(vector=vector))
    assert code == 0
    assert "pgvector 0.8.1 available, not installed" in out


def test_invalid_url_exits_two_without_echoing_it(monkeypatch, caplog):
    monkeypatch.setattr(db_check, "check", _fake_check(_report(), []))
    with caplog.at_level(logging.INFO, logger="specivo.db_check"):
        code = db_check.main(["--database-url", "postgresql://u:s3cret@h:notaport/d"])
    assert code == db_check.EXIT_NO_CONNECTION
    assert "not valid" in caplog.text
    assert "s3cret" not in caplog.text


@pytest.mark.parametrize("scheme", ["postgresql", "postgres", "postgresql+psycopg", "postgresql+psycopg2"])
def test_any_postgresql_driver_is_checked_through_asyncpg(scheme: str):
    assert db_check._async_url(f"{scheme}://a:b@h:1/d") == "postgresql+asyncpg://a:b@h:1/d"


def test_libpq_sslmode_is_checked_as_the_app_connects():
    assert (
        db_check._async_url("postgresql://a:b@h:1/d?sslmode=verify-full")
        == "postgresql+asyncpg://a:b@h:1/d?ssl=verify-full"
    )


def test_a_tls_file_option_in_the_url_exits_two_and_names_the_variable(monkeypatch, caplog):
    monkeypatch.setattr(db_check, "check", _fake_check(_report(), []))
    with caplog.at_level(logging.INFO, logger="specivo.db_check"):
        code = db_check.main(["--database-url", "postgresql://u:s3cret@h:5432/d?sslrootcert=/ca.pem"])
    assert code == db_check.EXIT_NO_CONNECTION
    assert "PGSSLROOTCERT" in caplog.text
    assert "s3cret" not in caplog.text


def test_a_refused_database_url_in_the_settings_exits_two(monkeypatch, caplog):
    from specivo.core import config

    monkeypatch.setattr(db_check, "check", _fake_check(_report(), []))
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:s3cret@h:5432/d?sslrootcert=/ca.pem")
    config.get_settings.cache_clear()
    try:
        with caplog.at_level(logging.INFO, logger="specivo.db_check"):
            code = db_check.main([])
    finally:
        config.get_settings.cache_clear()
    assert code == db_check.EXIT_NO_CONNECTION
    assert "PGSSLROOTCERT" in caplog.text
    assert "s3cret" not in caplog.text
