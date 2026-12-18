"""Migration 0160's frozen split and restore, without a database: what moves, its names, and the exact way back."""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_PATH = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0160_credential_broker_secrets_and_history.py"


def _migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("migration_0160", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


M = _migration()

CORPUS: list[tuple[Any, dict[str, Any], dict[str, str]]] = [
    # (config, kept config, moved secrets by name)
    ({"url": "https://git.example"}, {"url": "https://git.example"}, {}),
    (
        {"url": "https://git.example", "token": "t", "app": {"id": 7, "client_secret": "c", "inner": {}}},
        {"url": "https://git.example", "app": {"id": 7, "inner": {}}},
        {"token": "t", "app.client_secret": "c"},
    ),
    (
        {"hosts": ["a.example", {"password": "p"}], "plain": ["a", "b"]},
        {"plain": ["a", "b"]},
        {"hosts": json.dumps(["a.example", {"password": "p"}])},
    ),
    (
        {"db": {"url": "postgres://u:p@h/x", "port": 5432}, "private_key": {"pem": "k"}},
        {"db": {"port": 5432}},
        {"db.url": "postgres://u:p@h/x", "private_key": json.dumps({"pem": "k"})},
    ),
    (
        {"notify": "https://hooks.slack.com/services/T/B/x", "note": "Server=h;Password=p"},
        {},
        {"notify": "https://hooks.slack.com/services/T/B/x", "note": "Server=h;Password=p"},
    ),
    (["https://u:p@h.example"], {}, {"config": json.dumps(["https://u:p@h.example"])}),
    ("Bearer abc", {}, {"config": "Bearer abc"}),
    ({"a b": {"api token": 1}}, {"a b": {}}, {"a_b.api_token": "1"}),
    ({"k": {"token": "1"}, "k.token": "2"}, {"k": {}}, {"k.token": "1", "k.token#2": "2"}),
]


@pytest.mark.parametrize(("config", "kept", "secrets"), CORPUS)
def test_split_moves_what_the_check_refuses(config: Any, kept: dict, secrets: dict) -> None:
    original = copy.deepcopy(config)
    got_kept, got_secrets, origins = M._split(config)
    assert (got_kept, got_secrets) == (kept, secrets)
    assert set(origins) == set(secrets)
    assert config == original  # the input is not changed


@pytest.mark.parametrize(("config", "kept", "secrets"), CORPUS)
def test_restore_puts_every_value_back_exactly(config: Any, kept: dict, secrets: dict) -> None:
    got_kept, got_secrets, origins = M._split(config)
    blob = json.loads(json.dumps({"secrets": got_secrets, "origins": origins}))  # as sealed and read back
    assert M._restore(copy.deepcopy(got_kept), blob) == config


def test_restore_puts_secrets_registered_after_the_upgrade_at_the_top() -> None:
    blob = {"secrets": {"api_token": "t"}, "origins": {}}
    assert M._restore({"url": "u"}, blob) == {"url": "u", "api_token": "t"}
