"""DATABASE_URL is turned into the URL asyncpg takes: driver, TLS mode, refused TLS file options."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy.engine import make_url

from specivo.core.config import DatabaseUrlError, Settings, normalize_database_url

pytestmark = [pytest.mark.unit]

SECRET = "9c4f2e7a1b8d3f6e0a5c9b2d7e4f1a8c3b6d9e2f5a0c7b4e1d8f3a6c9b2e5d70"
BASE = "postgresql+asyncpg://app:s3cret-pass@db.example.com:5432/specivo"


def test_an_asyncpg_url_without_tls_options_is_returned_as_is() -> None:
    assert normalize_database_url(BASE) is BASE
    assert normalize_database_url(BASE + "?ssl=verify-full") == BASE + "?ssl=verify-full"


@pytest.mark.parametrize("scheme", ["postgresql", "postgres", "postgresql+psycopg", "postgresql+psycopg2"])
def test_any_postgresql_driver_becomes_asyncpg(scheme: str) -> None:
    assert normalize_database_url(f"{scheme}://a:b@h:1/d") == "postgresql+asyncpg://a:b@h:1/d"


@pytest.mark.parametrize("mode", ["disable", "allow", "prefer", "require", "verify-ca", "verify-full"])
def test_libpq_sslmode_becomes_asyncpg_ssl(mode: str) -> None:
    url = make_url(normalize_database_url(f"{BASE}?sslmode={mode}"))
    assert dict(url.query) == {"ssl": mode}
    # The connection arguments asyncpg receives: no sslmode, which it would reject.
    _, kwargs = url.get_dialect()().create_connect_args(url)
    assert kwargs["ssl"] == mode
    assert "sslmode" not in kwargs


def test_sslmode_keeps_the_password_and_other_options() -> None:
    url = make_url(normalize_database_url("postgresql://app:p%40ss%2Fword@h:5432/d?sslmode=require&command_timeout=30"))
    assert url.password == "p@ss/word"
    assert dict(url.query) == {"ssl": "require", "command_timeout": "30"}


def test_the_same_mode_twice_is_accepted_and_two_different_modes_are_refused() -> None:
    assert dict(make_url(normalize_database_url(f"{BASE}?sslmode=require&ssl=require")).query) == {"ssl": "require"}
    with pytest.raises(DatabaseUrlError, match="more than once"):
        normalize_database_url(f"{BASE}?sslmode=require&ssl=disable")
    with pytest.raises(DatabaseUrlError, match="more than once"):
        normalize_database_url(f"{BASE}?sslmode=require&sslmode=disable")


@pytest.mark.parametrize(
    ("option", "variable"),
    [("sslrootcert", "PGSSLROOTCERT"), ("sslcert", "PGSSLCERT"), ("sslkey", "PGSSLKEY"), ("sslcrl", "PGSSLCRL")],
)
def test_tls_file_options_are_refused_with_the_variable_to_use(option: str, variable: str) -> None:
    with pytest.raises(DatabaseUrlError) as caught:
        normalize_database_url(f"{BASE}?sslmode=verify-full&{option}=/certs/file.pem")
    assert variable in str(caught.value)
    assert "#database-tls" in str(caught.value)
    assert "s3cret-pass" not in str(caught.value)


@pytest.mark.parametrize("url", ["sqlite+aiosqlite:///x.db", "not a url", ""])
def test_other_urls_are_left_for_the_driver_to_report(url: str) -> None:
    assert normalize_database_url(url) == url


def test_settings_store_the_normalized_url() -> None:
    settings = Settings(secret_key=SECRET, database_url="postgresql://app:pw@db.example.com/specivo?sslmode=require")
    assert settings.database_url == "postgresql+asyncpg://app:pw@db.example.com/specivo?ssl=require"


def test_settings_refuse_a_tls_file_option_without_echoing_the_url() -> None:
    with pytest.raises(ValidationError) as caught:
        Settings(secret_key=SECRET, database_url=f"{BASE}?sslrootcert=/certs/ca.pem")
    assert "PGSSLROOTCERT" in str(caught.value)
    assert "s3cret-pass" not in str(caught.value)


@pytest.mark.parametrize(
    "option", ["sslnegotiation=direct", "sslpassword=x", "channel_binding=require", "gssencmode=disable"]
)
def test_libpq_only_options_are_refused(option: str) -> None:
    with pytest.raises(DatabaseUrlError, match="does not support"):
        normalize_database_url(f"{BASE}?sslmode=require&{option}")


def test_settings_name_the_replica_url_when_rejecting_its_tls_option() -> None:
    with pytest.raises(ValidationError) as caught:
        Settings(secret_key=SECRET, database_replica_url=f"{BASE}?sslrootcert=/certs/ca.pem")
    error = caught.value.errors(include_input=False)[0]
    assert error["loc"] == ("database_replica_url",)
    assert "DATABASE_REPLICA_URL holds sslrootcert=" in error["msg"]
