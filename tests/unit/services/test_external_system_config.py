"""``specivo.services.external_system_config``: what counts as a secret, sealing, and the update contract."""

from __future__ import annotations

import pytest

from specivo.core.secret_box import SecretUnreadableError
from specivo.services.external_system_config import (
    SECRET_MASK,
    SealedSecrets,
    find_secret,
    is_secret_name,
    is_secret_value,
    scope_for_check,
    seal_secrets,
    secrets_problem,
    unseal,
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
        # Run-together words that start or end like a secret.
        "secretkey",
        "accesskey",
        "tokenvalue",
        "passwordhash",
        # Compatibility forms are folded before matching (fullwidth letters).
        "ＴＯＫＥＮ",
        "API_KEY",
        # An ``*_id`` whose id is itself a secret is not on the allow-list.
        "secret_id",
        "vault_secret_id",
        "session_id",
        "SessionId",
    ],
)
def test_secret_names(name: str) -> None:
    assert is_secret_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "url",
        "base_url",
        "group",
        "client_id",
        "username",
        "timeout",
        "verify_tls",
        "connection_timeout",
        # The allow-list: ids, and names that only sound secret.
        "key_id",
        "token_id",
        "project_key",
        "public_key",
        "include_private",
        "Include_Private",
    ],
)
def test_plain_names(name: str) -> None:
    assert not is_secret_name(name)


@pytest.mark.parametrize(
    "value",
    [
        # 1. Bearer or token followed by a long value, anywhere.
        "Authorization: Bearer abcdefgh123",
        "token abcdefgh12345678",
        # 2. A secret name followed by = or :.
        "pass=x",
        "user=a;passwd=b",
        "client_secret=abc",
        "token: abc",
        "Server=h;Password=p",
        "x-api-key: abc",
        # 3. user:pass@host without a scheme.
        "admin:hunter2@db.example",
        # 4. Secret parameters in a URL's query or fragment.
        "https://h.example/cb?state=1&access_token=abc",
        "https://h.example/cb#state=1&access_token=abc",
        # 5. JSON inside a string is searched.
        '{"nested": {"password": "x"}}',
        '[1, "Bearer abcdefgh123"]',
        # 6. Well-known token prefixes.
        "ghp_" + "a" * 36,
        "gho_" + "b" * 36,
        "github_pat_" + "c" * 30,
        "glpat-" + "d" * 20,
        "xoxb-1234-5678-abcdefghijkl",
        "sk-" + "e" * 40,
        "AKIA" + "ABCDEFGHIJKLMNOP",
        # Kept from before.
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        "https://u:p@h.example",
        "https://hooks.slack.com/services/T0/B0/xyz",
    ],
)
def test_secret_values(value: str) -> None:
    assert find_secret({"setting": value}) == "setting"


@pytest.mark.parametrize(
    "value",
    [
        "Basic setup",
        "https://git.example/api?page=2#section",
        "git@github.example:acme/web.git",
        "keys are rotated monthly",
        "token-based sign-in",
        "[1, 2, 3]",
        "{not json",
        "task-runner",
        "sk-short",
        "someone@example.com",
    ],
)
def test_plain_values(value: str) -> None:
    assert not is_secret_value(value)
    assert find_secret({"setting": value}) is None


@pytest.mark.parametrize(
    ("value", "path"),
    [
        ({"webhooks": [{"secret": "s"}]}, "webhooks"),
        ({"hooks": [{"secret": "s"}]}, "hooks[0].secret"),
        ({"a": {"b": [1, "Bearer abcdefgh123"]}}, "a.b[1]"),
        ({"dsn_like": "postgres://u:p@h/db"}, "dsn_like"),
        ({"url": "https://token@github.example/x"}, "url"),
        ({"url": "https://h.example/?sig=1&apiKey=2"}, "url"),
        ({"url": "https://discord.com/api/webhooks/1/abc"}, "url"),
        ({"c": "Data Source=h;Pwd = x"}, "c"),
        ({"c": "-----BEGIN CERTIFICATE-----"}, "c"),
        ({"c": '{"inner": ["pass=x"]}'}, "c"),
    ],
)
def test_find_secret_reports_the_path(value: dict, path: str) -> None:
    assert find_secret(value) == path


def test_a_key_that_looks_secret_is_refused_and_hidden_in_the_path() -> None:
    leaked = "ghp_" + "a" * 36
    assert find_secret({"tokens_by_name": {leaked: "x"}}) == "tokens_by_name"
    assert find_secret({"by_name": {leaked: "plain"}}) == "by_name.<key>"
    assert find_secret({"by_name": {leaked: "plain"}}, "scope", names=False) == "scope.by_name.<key>"
    assert find_secret({leaked: 1}) == "<key>"


def test_find_secret_by_value_only_lets_permission_names_pass() -> None:
    scope = {"permissions": {"secrets": "read", "gpg_keys": "read"}, "include_private": True}
    assert find_secret(scope, "scope", names=False) is None
    assert find_secret(scope, "scope") == "scope.permissions.secrets"
    assert find_secret({"note": "token: abc"}, "scope", names=False) == "scope.note"


def test_a_scope_keeps_its_name_check_outside_permission_levels() -> None:
    allowed = {"permissions": {"secrets": "read", "gpg_keys": "WRITE", "actions": "none"}, "include_private": True}
    assert find_secret(scope_for_check(allowed), "scope") is None
    # A short secret under a secret name is caught by its name, which a value check alone misses.
    assert find_secret(scope_for_check({"token": "abc123"}), "scope") == "scope.token"
    # A permission entry whose value is not an access level is still checked.
    assert (
        find_secret(scope_for_check({"permissions": {"secrets": "s3cr3t-value"}}), "scope")
        == "scope.permissions.secrets"
    )
    assert scope_for_check(["not", "a", "map"]) == ["not", "a", "map"]


@pytest.mark.parametrize(
    "value",
    ["Bearer abcd", "Authorization: Basic dXNlcjpwYXNz", "basic YWxhZGRpbjpvcGVuc2VzYW1l"],
)
def test_short_bearer_and_basic_credentials_are_secret(value: str) -> None:
    assert is_secret_value(value)


@pytest.mark.parametrize("value", ["Basic setup", "basic authentication", "bearer of"])
def test_words_after_basic_or_bearer_are_not_secret(value: str) -> None:
    assert not is_secret_value(value)


def test_find_secret_lets_plain_settings_pass() -> None:
    config = {
        "url": "https://git.example/api?page=2",
        "hosts": ["a.example", {"name": "b"}],
        "ssh": "git.example",
        "note": "keys are rotated monthly",
        "retries": 3,
        "project_key": "ACME",
        "include_private": False,
        "app_id": 12,
    }
    assert find_secret(config) is None


def test_secrets_problem() -> None:
    assert secrets_problem({"token": "x"}, {"url": "u"}) is None
    assert "stands for" in (secrets_problem({"token": SECRET_MASK}, {}) or "")
    assert "non-empty" in (secrets_problem({"token": ""}, {}) or "")
    assert "non-empty" in (secrets_problem({"token": 1}, {}) or "")
    assert "config key" in (secrets_problem({"url": "x"}, {"url": "u"}) or "")
    assert "at most 50" in (secrets_problem({f"s{n}": "v" for n in range(51)}, {}) or "")
    assert secrets_problem({f"s{n}": "v" for n in range(50)}, {}) is None
    assert "8192 bytes" in (secrets_problem({"token": "é" * 4097}, {}) or "")
    assert secrets_problem({"token": "x" * 8192}, {}) is None
    problem = secrets_problem({"bad name": "sample-value"}, {}) or ""
    assert "name" in problem and "sample-value" not in problem


def test_seal_and_unseal() -> None:
    secrets = {"token": "sample-token", "client_secret": "sample-secret"}
    sealed = seal_secrets(secrets)
    assert sealed is not None and "sample-token" not in sealed
    assert unseal_secrets(sealed) == secrets
    assert unseal(sealed) == SealedSecrets(secrets, {})
    assert seal_secrets({}) is None
    assert unseal(None) == SealedSecrets()
    with pytest.raises(SecretUnreadableError):
        unseal_secrets(sealed[:-4] + "AAAA")


def test_origins_travel_with_their_secrets() -> None:
    origins = {"db.url": {"path": ["db", "url"], "json": False}, "gone": {"path": ["gone"], "json": False}}
    sealed = seal_secrets({"db.url": "postgres://u:p@h/x"}, origins)
    assert unseal(sealed).origins == {"db.url": {"path": ["db", "url"], "json": False}}


def test_update_secrets_keeps_masked_removes_absent_and_replaces_the_rest() -> None:
    origin = {"path": ["keep"], "json": False}
    stored = SealedSecrets({"keep": "k", "drop": "d", "change": "c"}, {"keep": origin, "drop": origin})
    updated = update_secrets(stored, {"keep": SECRET_MASK, "change": "c2", "new": "n"})
    assert updated == SealedSecrets({"keep": "k", "change": "c2", "new": "n"}, {"keep": origin})
    assert update_secrets(stored, {}) == SealedSecrets()
    with pytest.raises(KeyError):
        update_secrets(stored, {"unknown": SECRET_MASK})


def test_long_public_scalar_requires_review_before_it_can_be_stored():
    assert not is_secret_value("a" * 2048)
    assert is_secret_value("a" * 2049)
