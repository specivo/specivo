"""``specivo.services.external_system_config``: what counts as a secret, sealing, and the update contract."""

from __future__ import annotations

import pytest

from specivo.core.secret_box import SecretUnreadableError
from specivo.services.external_system_config import (
    SECRET_MASK,
    find_secret,
    is_secret_name,
    seal_secrets,
    secrets_problem,
    unseal_secrets,
    update_secrets,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "name",
    [
        "token",
        "api_token",
        "AccessToken",
        "accesstoken",
        "client_secret",
        "clientSecret",
        "password",
        "db_passwd",
        "pass",
        "pwd",
        "private_key",
        "apiKey",
        "ssh-key",
        "credentials",
        "auth",
        "basic_auth",
        "session_cookie",
        "signature",
        "bearer",
        "jwt",
        "dsn",
        "cert_pem",
        "webhook_url",
        "hmac",
        "seed",
        "otp",
        "salt",
        "conn",
    ],
)
def test_secret_names(name: str) -> None:
    assert is_secret_name(name)


@pytest.mark.parametrize(
    "name",
    ["url", "base_url", "group", "client_id", "username", "timeout", "verify_tls", "monkey", "connection_timeout"],
)
def test_plain_names(name: str) -> None:
    assert not is_secret_name(name)


@pytest.mark.parametrize(
    ("value", "path"),
    [
        ({"webhooks": [{"secret": "s"}]}, "webhooks"),
        ({"hooks": [{"secret": "s"}]}, "hooks[0].secret"),
        ({"a": {"b": [1, "Bearer x"]}}, "a.b[1]"),
        ({"dsn_like": "postgres://u:p@h/db"}, "dsn_like"),
        ({"url": "https://token@github.example/x"}, "url"),
        ({"url": "https://h.example/?sig=1&apiKey=2"}, "url"),
        ({"url": "https://discord.com/api/webhooks/1/abc"}, "url"),
        ({"c": "Data Source=h;Pwd = x"}, "c"),
        ({"c": "basic dXNlcjpwYXNz"}, "c"),
        ({"c": "-----BEGIN CERTIFICATE-----"}, "c"),
    ],
)
def test_find_secret_finds_names_and_values_at_any_depth(value: dict, path: str) -> None:
    assert find_secret(value) == path


def test_find_secret_lets_plain_settings_pass() -> None:
    config = {
        "url": "https://git.example/api?page=2",
        "hosts": ["a.example", {"name": "b"}],
        "ssh": "git.example",
        "note": "keys are rotated monthly",
        "retries": 3,
    }
    assert find_secret(config) is None


def test_secrets_problem() -> None:
    assert secrets_problem({"token": "x"}, {"url": "u"}) is None
    assert "stands for" in (secrets_problem({"token": SECRET_MASK}, {}) or "")
    assert "non-empty" in (secrets_problem({"token": ""}, {}) or "")
    assert "non-empty" in (secrets_problem({"token": 1}, {}) or "")
    assert "config key" in (secrets_problem({"url": "x"}, {"url": "u"}) or "")
    problem = secrets_problem({"bad name": "sample-value"}, {}) or ""
    assert "name" in problem and "sample-value" not in problem


def test_seal_and_unseal() -> None:
    secrets = {"token": "sample-token", "client_secret": "sample-secret"}
    sealed = seal_secrets(secrets)
    assert sealed is not None and "sample-token" not in sealed
    assert unseal_secrets(sealed) == secrets
    assert seal_secrets({}) is None
    assert unseal_secrets(None) == {}
    with pytest.raises(SecretUnreadableError):
        unseal_secrets(sealed[:-4] + "AAAA")


def test_update_secrets_keeps_masked_removes_absent_and_replaces_the_rest() -> None:
    stored = {"keep": "k", "drop": "d", "change": "c"}
    assert update_secrets(stored, {"keep": SECRET_MASK, "change": "c2", "new": "n"}) == {
        "keep": "k",
        "change": "c2",
        "new": "n",
    }
    assert update_secrets(stored, {}) == {}
    with pytest.raises(KeyError):
        update_secrets(stored, {"unknown": SECRET_MASK})
