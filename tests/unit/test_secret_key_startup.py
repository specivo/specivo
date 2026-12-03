"""The application refuses to start with a missing, short or public SECRET_KEY."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from specivo.core.config import Settings, is_public_secret_key

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
GOOD_KEY = "0123456789abcdef" * 8
PASSWORDS = (
    "POSTGRES_PASSWORD=pg-test-password\nVALKEY_PASSWORD=valkey-test-password\n"
    "MEDIA_VALKEY_PASSWORD=media-valkey-test-password\n"
)
APP_SERVICES = ("api", "celery-worker", "celery-embeddings", "celery-beat")
PUBLIC_KEYS = [
    "dev-insecure-key-change-me-in-production-please",
    "dev-secret-key-minimum-32-bytes-for-hs256-signing",
    "change-me-generate-a-real-secret-key",
    "Change-Me-" + "x" * 40,
    "a-long-random-string-you-generated",
    "ci-test-secret-key-minimum-32-bytes-for-hs256",
    "any-string-of-at-least-32-characters-long",
]
DEV_KEY = "dev-secret-key-minimum-32-bytes-for-hs256-signing"


@pytest.fixture(autouse=True)
def _production_mode(monkeypatch):
    """The suite sets ALLOW_INSECURE_SECRET_KEY for everyone else; these tests run without it."""
    monkeypatch.delenv("ALLOW_INSECURE_SECRET_KEY", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)


def _settings(**overrides) -> Settings:
    values = {
        "database_url": "postgresql+asyncpg://u:p@localhost/db",
        "redis_url": "redis://localhost:6379/0",
        "secret_key": GOOD_KEY,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_a_generated_key_is_accepted():
    assert _settings().secret_key == GOOD_KEY


def test_a_missing_key_is_refused():
    values = {"database_url": "postgresql+asyncpg://u:p@localhost/db", "redis_url": "redis://localhost:6379/0"}
    with pytest.raises(ValidationError, match="secret_key"):
        Settings(_env_file=None, **values)


@pytest.mark.parametrize("short", ["", "short", "x" * 31])
def test_a_short_key_is_refused_and_not_echoed(short):
    with pytest.raises(ValidationError) as exc:
        _settings(secret_key=short)
    assert "at least 32 bytes" in str(exc.value)
    if short:
        assert f"'{short}'" not in str(exc.value)


@pytest.mark.parametrize("key", PUBLIC_KEYS)
def test_a_public_key_is_refused_and_not_echoed(key):
    assert is_public_secret_key(key)
    with pytest.raises(ValidationError) as exc:
        _settings(secret_key=key)
    assert "placeholder" in str(exc.value)
    assert key.strip() not in str(exc.value)


@pytest.mark.parametrize("flag", [True, "1", "yes", "on"])
def test_the_explicit_dev_mode_allows_the_shipped_dev_keys_only(flag, caplog):
    with caplog.at_level("CRITICAL"):
        assert _settings(secret_key=DEV_KEY, allow_insecure_secret_key=flag).secret_key == DEV_KEY
    assert "ALLOW_INSECURE_SECRET_KEY" in caplog.text
    assert DEV_KEY not in caplog.text
    for other in ("change-me-generate-a-real-secret-key", "a-long-random-string-you-generated"):
        with pytest.raises(ValidationError):
            _settings(secret_key=other, allow_insecure_secret_key=flag)


def test_the_dev_mode_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", DEV_KEY)
    monkeypatch.setenv("ALLOW_INSECURE_SECRET_KEY", "true")
    values = {"database_url": "postgresql+asyncpg://u:p@localhost/db", "redis_url": "redis://localhost:6379/0"}
    assert Settings(_env_file=None, **values).secret_key == DEV_KEY


def test_the_key_is_not_in_the_settings_repr():
    assert GOOD_KEY not in repr(_settings())


def test_configure_and_config_agree_on_the_public_prefixes():
    import importlib.util

    from specivo.core.config import _PUBLIC_SECRET_KEY_PREFIXES

    spec = importlib.util.spec_from_file_location("configure_sync_check", ROOT / "scripts" / "configure.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.PUBLIC_KEY_PREFIXES == _PUBLIC_SECRET_KEY_PREFIXES


def test_debug_alone_does_not_allow_a_public_key():
    with pytest.raises(ValidationError):
        _settings(secret_key=DEV_KEY, debug=True)


def test_a_short_key_is_refused_in_dev_mode_too():
    with pytest.raises(ValidationError):
        _settings(secret_key="short", allow_insecure_secret_key=True)


# ---------------------------------------------------------------------------
# The compose files
# ---------------------------------------------------------------------------


def _compose(name: str) -> dict:
    return yaml.safe_load((ROOT / name).read_text())


def test_production_compose_has_no_default_key_and_requires_one():
    text = (ROOT / "docker-compose.yml").read_text()
    assert "dev-insecure" not in text
    assert ".env.local" not in text
    services = _compose("docker-compose.yml")["services"]
    for name in APP_SERVICES:
        assert services[name]["environment"]["SECRET_KEY"].startswith("${SECRET_KEY:?"), name


def test_dev_overlay_sets_its_own_key_in_the_explicit_dev_mode():
    services = _compose("docker-compose.dev.yml")["services"]
    for name in APP_SERVICES:
        env = services[name]["environment"]
        assert is_public_secret_key(env["SECRET_KEY"]), name
        assert env["ALLOW_INSECURE_SECRET_KEY"] == "true", name


def test_published_key_examples_in_the_repo_are_refused():
    """A key literal in the docs or CI that people may copy must be one the app refuses."""
    import re

    paths = [ROOT / ".github/workflows/ci.yml", ROOT / "scripts/mcp_eval/README.md"]
    paths += [ROOT / "docs/guide/en/install/configuration.md", ROOT / "docs/INSTALL.md", ROOT / "README.md"]
    for path in paths:
        for match in re.finditer(r"SECRET_KEY[:=]\s*([A-Za-z0-9._-]{32,})", path.read_text()):
            assert is_public_secret_key(match.group(1)), (path.name, match.group(1)[:12])


def test_no_example_file_ships_a_usable_key():
    assert not (ROOT / ".env.local.example").exists()
    lines = (ROOT / ".env.example").read_text().splitlines()
    assert "SECRET_KEY=" in lines


needs_compose = pytest.mark.skipif(
    shutil.which("docker") is None
    or subprocess.run(["docker", "compose", "version"], capture_output=True, check=False).returncode != 0,
    reason="needs the docker compose plugin",
)


def _config(tmp_path: Path, *files: str, env: dict[str, str] | None = None, dotenv: str | None = None):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    for name in ("docker-compose.yml", "docker-compose.dev.yml"):
        shutil.copy(ROOT / name, work / name)
    if dotenv is not None:
        (work / ".env").write_text(dotenv)
    cmd = ["docker", "compose", "--project-directory", str(work)]
    for f in files:
        cmd += ["-f", str(work / f)]
    environ = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            "SECRET_KEY",
            "POSTGRES_PASSWORD",
            "VALKEY_PASSWORD",
            "MEDIA_VALKEY_PASSWORD",
            "COMPOSE_FILE",
            "COMPOSE_PROJECT_NAME",
        )
    }
    environ.update(env or {})
    return subprocess.run(
        [*cmd, "config", "--format", "json"], capture_output=True, text=True, env=environ, check=False
    )


@needs_compose
def test_compose_stops_without_a_key(tmp_path):
    # Only the key is missing: compose reports one missing variable, in an
    # order that differs between versions.
    result = _config(tmp_path, "docker-compose.yml", dotenv=PASSWORDS)
    assert result.returncode != 0
    assert "SECRET_KEY is not set" in result.stderr


@needs_compose
def test_compose_stops_on_an_empty_key(tmp_path):
    result = _config(tmp_path, "docker-compose.yml", dotenv=f"SECRET_KEY=\n{PASSWORDS}")
    assert result.returncode != 0
    assert "SECRET_KEY is not set" in result.stderr


@needs_compose
def test_compose_reads_the_key_from_env_only(tmp_path):
    result = _config(tmp_path, "docker-compose.yml", dotenv=f"SECRET_KEY={GOOD_KEY}\n{PASSWORDS}")
    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    for name in APP_SERVICES:
        assert services[name]["environment"]["SECRET_KEY"] == GOOD_KEY, name


@needs_compose
def test_dev_overlay_works_with_a_placeholder_for_the_substitution(tmp_path):
    result = _config(
        tmp_path,
        "docker-compose.yml",
        "docker-compose.dev.yml",
        env={"SECRET_KEY": "dev", "POSTGRES_PASSWORD": "dev", "VALKEY_PASSWORD": "dev", "MEDIA_VALKEY_PASSWORD": "dev"},
    )
    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    assert services["api"]["environment"]["SECRET_KEY"] == "dev-secret-key-minimum-32-bytes-for-hs256-signing"
    assert services["api"]["environment"]["ALLOW_INSECURE_SECRET_KEY"] == "true"
