"""``specivo.services.external_system_config``: which keys are secret, the masked form, sealing and unsealing."""

from __future__ import annotations

import pytest

from specivo.core.secret_box import SecretUnreadableError
from specivo.services.external_system_config import SECRET_MASK, is_secret_key, seal_config, unseal_config

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "name",
    [
        "token",
        "api_token",
        "AccessToken",
        "client_secret",
        "password",
        "db_passwd",
        "pwd",
        "private_key",
        "apiKey",
        "ssh-key",
        "credentials",
        "auth",
        "basic_auth",
        "session_cookie",
        "signature",
    ],
)
def test_secret_names(name: str) -> None:
    assert is_secret_key(name)


@pytest.mark.parametrize("name", ["url", "base_url", "group", "client_id", "username", "timeout", "verify_tls"])
def test_plain_names(name: str) -> None:
    assert not is_secret_key(name)


def test_seal_masks_every_secret_at_any_depth_and_unseal_restores_it() -> None:
    config = {
        "url": "https://git.example",
        "token": "sample-token",
        "app": {"client_id": "acme", "client_secret": "sample-secret", "nested": {"password": "sample-pw"}},
        "auth": {"user": "bot", "pass": "sample-pass"},
        "list": [{"token": "kept-in-list"}],
    }
    masked, sealed = seal_config(config)

    assert masked == {
        "url": "https://git.example",
        "token": SECRET_MASK,
        "app": {"client_id": "acme", "client_secret": SECRET_MASK, "nested": {"password": SECRET_MASK}},
        "auth": SECRET_MASK,
        "list": [{"token": "kept-in-list"}],  # lists are not searched
    }
    assert sealed is not None
    for value in ("sample-token", "sample-secret", "sample-pw", "sample-pass"):
        assert value not in sealed
    assert unseal_config(masked, sealed) == config


def test_config_without_secrets_seals_nothing() -> None:
    config = {"url": "https://git.example", "group": {"name": "acme"}}
    assert seal_config(config) == (config, None)
    assert unseal_config(config, None) == config


def test_unseal_with_a_broken_token_is_refused() -> None:
    masked, sealed = seal_config({"token": "sample-token"})
    assert sealed is not None
    with pytest.raises(SecretUnreadableError):
        unseal_config(masked, sealed[:-4] + "AAAA")
