"""``scripts/configure.py`` writes one ``.env`` with the SECRET_KEY, readable by its owner only."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
from pathlib import Path

import pytest
import yaml

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.name == "nt", reason="POSIX file modes"),
]

CONFIGURE_PY = Path(__file__).resolve().parents[2] / "scripts" / "configure.py"


@pytest.fixture
def configure(monkeypatch, tmp_path):
    """The configure module, pointed at an empty project directory, answering every prompt."""
    spec = importlib.util.spec_from_file_location("specivo_configure_under_test", CONFIGURE_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(module, "ask", lambda prompt, default="": default)
    monkeypatch.setattr(module, "ask_yes_no", lambda prompt, default=True: True)
    monkeypatch.setattr(module, "ask_password", lambda prompt, min_length=8: "admin-password-123")
    # A permissive umask, so the test cannot pass on the umask alone.
    old_umask = os.umask(0o022)
    try:
        yield module
    finally:
        os.umask(old_umask)


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _env_values(path: Path) -> dict[str, str]:
    return dict(
        line.split("=", 1) for line in path.read_text().splitlines() if "=" in line and not line.startswith("#")
    )


def test_secrets_files_are_owner_only(configure, tmp_path):
    configure.main()

    bootstrap = tmp_path / "specivo-data" / ".bootstrap.json"
    for path in (tmp_path / ".env", bootstrap):
        assert _mode(path) == 0o600, path.name
    assert "POSTGRES_PASSWORD=" in (tmp_path / ".env").read_text()
    assert json.loads(bootstrap.read_text())["password"] == "admin-password-123"


def test_secret_key_is_written_to_env_only(configure, tmp_path):
    """Docker Compose reads ``.env`` and nothing else, so the key must be there."""
    configure.main()

    env = tmp_path / ".env"
    assert env.read_text().count("SECRET_KEY=") == 1
    key = _env_values(env)["SECRET_KEY"]
    assert len(key) == 128
    assert not (tmp_path / ".env.local").exists()


def test_cors_origins_is_a_json_list(configure, tmp_path):
    """The setting is a list; a bare URL stops the app from starting."""
    configure.main()

    assert json.loads(_env_values(tmp_path / ".env")["CORS_ORIGINS"]) == ["http://localhost:9933"]


def test_rerun_keeps_the_secret_key_in_use(configure, tmp_path):
    configure.main()
    first = _env_values(tmp_path / ".env")["SECRET_KEY"]

    configure.main()

    assert _env_values(tmp_path / ".env")["SECRET_KEY"] == first


def test_key_only_in_a_leftover_env_local_is_carried_into_env(configure, tmp_path, capsys):
    old_key = "k1" + "0123456789abcdef" * 4
    (tmp_path / ".env.local").write_text(f"SECRET_KEY={old_key}\n")

    configure.main()

    assert _env_values(tmp_path / ".env")["SECRET_KEY"] == old_key
    out = capsys.readouterr().out
    assert ".env.local is no longer read" in out
    assert old_key not in out


@pytest.mark.parametrize(
    "bad", ["", "short", "dev-insecure-key-change-me-in-production-please", "change-me-" + "x" * 40, "a" * 64]
)
def test_unusable_existing_keys_are_replaced(configure, tmp_path, bad):
    (tmp_path / ".env").write_text(f"SECRET_KEY={bad}\n")

    configure.main()

    key = _env_values(tmp_path / ".env")["SECRET_KEY"]
    assert key != bad
    assert len(key) == 128


def test_two_different_keys_keep_the_one_make_up_used(configure, tmp_path, capsys):
    key_env, key_local = "e" * 10 + "0123456789abcdef" * 4, "l" * 10 + "fedcba9876543210" * 4
    (tmp_path / ".env").write_text(f"SECRET_KEY={key_env}\n")
    (tmp_path / ".env.local").write_text(f"export SECRET_KEY='{key_local}'\n")

    configure.main()

    assert _env_values(tmp_path / ".env")["SECRET_KEY"] == key_local
    out = capsys.readouterr().out
    assert "hold different SECRET_KEY" in out
    assert key_env not in out
    assert key_local not in out


def test_a_key_with_shell_characters_is_written_quoted(configure):
    assert configure.quote_env_value("abc") == "abc"
    assert configure.quote_env_value("a$b#c") == "'a$b#c'"


def test_rerun_narrows_an_existing_readable_file(configure, tmp_path):
    env = tmp_path / ".env"
    env.write_text("SECRET_KEY=old\n")
    env.chmod(0o644)

    configure.main()

    assert _mode(env) == 0o600
    assert "SECRET_KEY=old\n" not in env.read_text()


def test_write_private_creates_the_file_with_owner_only_mode(configure, tmp_path):
    target = tmp_path / "secret.txt"
    configure.write_private(target, "value\n")
    assert target.read_text() == "value\n"
    assert _mode(target) == 0o600


# ---------------------------------------------------------------------------
# Passwords of the bundled PostgreSQL and Valkey
# ---------------------------------------------------------------------------


def test_fresh_install_generates_url_safe_random_passwords(configure, tmp_path):
    configure.main()

    values = _env_values(tmp_path / ".env")
    for name in ("POSTGRES_PASSWORD", "VALKEY_PASSWORD", "MEDIA_VALKEY_PASSWORD"):
        assert len(values[name]) >= 40
        assert configure.is_url_safe_password(values[name])
        assert values[name] != "specivo"
    assert len({values["POSTGRES_PASSWORD"], values["VALKEY_PASSWORD"], values["MEDIA_VALKEY_PASSWORD"]}) == 3
    assert "DATABASE_URL" not in values  # compose builds it from the password
    assert "REDIS_URL" not in values


def test_each_run_on_a_fresh_directory_makes_new_passwords(configure, tmp_path):
    configure.main()
    first = _env_values(tmp_path / ".env")
    (tmp_path / ".env").unlink()

    configure.main()

    second = _env_values(tmp_path / ".env")
    assert second["POSTGRES_PASSWORD"] != first["POSTGRES_PASSWORD"]
    assert second["VALKEY_PASSWORD"] != first["VALKEY_PASSWORD"]


def test_rerun_keeps_both_passwords_once_the_database_exists(configure, tmp_path):
    configure.main()
    first = _env_values(tmp_path / ".env")
    pg = tmp_path / "specivo-data" / "postgresql" / "18" / "docker"  # Postgres has initialised it
    pg.mkdir(parents=True)
    (pg / "PG_VERSION").write_text("18\n")

    configure.main()

    second = _env_values(tmp_path / ".env")
    assert second["POSTGRES_PASSWORD"] == first["POSTGRES_PASSWORD"]
    assert second["VALKEY_PASSWORD"] == first["VALKEY_PASSWORD"]


def test_existing_data_directory_gets_no_generated_postgres_password(configure, tmp_path, capsys):
    """Postgres applies the password only at first init: a new one would not match the data."""
    data = tmp_path / "specivo-data" / "postgresql" / "18" / "docker"
    data.mkdir(parents=True)
    (data / "PG_VERSION").write_text("18\n")

    configure.main()

    env = (tmp_path / ".env").read_text()
    values = _env_values(tmp_path / ".env")
    assert "POSTGRES_PASSWORD" not in values
    assert "# POSTGRES_PASSWORD=" in env
    assert len(values["VALKEY_PASSWORD"]) >= 40  # Valkey takes a new password at any start
    assert "NOT SET" in capsys.readouterr().out


def test_existing_data_directory_keeps_the_password_env_has(configure, tmp_path):
    data = tmp_path / "specivo-data" / "postgresql" / "18" / "docker"
    data.mkdir(parents=True)
    (data / "PG_VERSION").write_text("18\n")
    strong = "Kq7-strong_existing.password~42"
    (tmp_path / ".env").write_text(f"POSTGRES_PASSWORD={strong}\n")

    configure.main()

    assert _env_values(tmp_path / ".env")["POSTGRES_PASSWORD"] == strong


def test_empty_data_directory_replaces_an_unsafe_password(configure, tmp_path):
    (tmp_path / "specivo-data" / "postgresql").mkdir(parents=True)
    (tmp_path / ".env").write_text("POSTGRES_PASSWORD=p@ss:w/rd#1\nVALKEY_PASSWORD=a b\n")  # unsafe in a URL

    configure.main()

    values = _env_values(tmp_path / ".env")
    assert configure.is_url_safe_password(values["POSTGRES_PASSWORD"])
    assert configure.is_url_safe_password(values["VALKEY_PASSWORD"])


def test_unsafe_password_for_an_existing_database_is_not_replaced_or_trusted(configure, tmp_path, capsys):
    data = tmp_path / "specivo-data" / "postgresql" / "18"
    data.mkdir(parents=True)
    (data / "PG_VERSION").write_text("18\n")
    (tmp_path / ".env").write_text("POSTGRES_PASSWORD=p@ss:w/rd#1\n")

    configure.main()

    assert "POSTGRES_PASSWORD" not in _env_values(tmp_path / ".env")
    assert "p@ss" not in capsys.readouterr().out


def test_external_database_and_valkey_write_their_urls_and_no_postgres_password(configure, tmp_path, monkeypatch):
    answers = {
        "DATABASE_URL": "postgresql+asyncpg://me:pw@db.example.com:5432/specivo",
        "REDIS_URL": "redis://:pw@cache.example.com:6379/0",
    }
    monkeypatch.setattr(configure, "ask", lambda prompt, default="": answers.get(prompt, default))
    monkeypatch.setattr(configure, "ask_yes_no", lambda prompt, default=True: "bundled" not in prompt and default)

    configure.main()

    values = _env_values(tmp_path / ".env")
    assert values["DATABASE_URL"] == answers["DATABASE_URL"]
    assert values["REDIS_URL"] == answers["REDIS_URL"]
    assert "POSTGRES_PASSWORD" not in values
    assert "VALKEY_PASSWORD" in values  # the bundled service stays in the compose file and needs one
    override = yaml.safe_load((tmp_path / configure.OVERRIDE_NAME).read_text())
    assert override == {"services": {"db": {"profiles": ["bundled-db"]}, "valkey": {"profiles": ["bundled-valkey"]}}}


def test_bundled_services_get_no_override(configure, tmp_path):
    configure.main()
    assert not (tmp_path / configure.OVERRIDE_NAME).exists()


def test_override_follows_the_answers_on_a_rerun(configure, tmp_path):
    path = tmp_path / configure.OVERRIDE_NAME
    assert configure.write_service_override(tmp_path, ["db"]).startswith("Written")
    assert yaml.safe_load(path.read_text()) == {"services": {"db": {"profiles": ["bundled-db"]}}}
    configure.write_service_override(tmp_path, ["db", "valkey"])
    assert set(yaml.safe_load(path.read_text())["services"]) == {"db", "valkey"}
    assert configure.write_service_override(tmp_path, []).startswith("Removed")
    assert not path.exists()


def test_our_override_with_lines_added_by_hand_is_left_alone(configure, tmp_path):
    path = tmp_path / configure.OVERRIDE_NAME
    configure.write_service_override(tmp_path, ["db"])
    path.write_text(path.read_text() + '  api:\n    volumes: ["./certs/db-ca.crt:/run/specivo/db-ca.crt:ro"]\n')
    before = path.read_text()
    assert "add" in configure.write_service_override(tmp_path, ["db", "valkey"])
    assert configure.write_service_override(tmp_path, []) == ""
    assert path.read_text() == before


def test_someone_elses_override_is_never_changed(configure, tmp_path):
    path = tmp_path / configure.OVERRIDE_NAME
    path.write_text("services:\n  api:\n    environment:\n      FOO: bar\n")
    before = path.read_text()
    note = configure.write_service_override(tmp_path, ["db"])
    assert path.read_text() == before
    assert "profiles: [bundled-db]" in note
    assert configure.write_service_override(tmp_path, []) == ""
    assert path.read_text() == before


def test_passwords_are_never_printed(configure, tmp_path, capsys):
    configure.main()

    values = _env_values(tmp_path / ".env")
    out = capsys.readouterr().out
    for name in ("POSTGRES_PASSWORD", "VALKEY_PASSWORD", "MEDIA_VALKEY_PASSWORD", "SECRET_KEY"):
        assert values[name] not in out


@pytest.mark.parametrize(
    ("value", "safe"),
    [
        ("abc-DEF_123.~", True),
        ("", False),
        ("a b", False),
        ("a@b", False),
        ("a:b", False),
        ("a/b", False),
        ("a%20b", False),
    ],
)
def test_url_safe_password_check(configure, value, safe):
    assert configure.is_url_safe_password(value) is safe


def test_data_dir_is_empty_helper(configure, tmp_path):
    assert configure.data_dir_is_empty(tmp_path / "missing")
    (tmp_path / "empty").mkdir()
    assert configure.data_dir_is_empty(tmp_path / "empty")
    (tmp_path / "empty" / "x").write_text("1")
    assert not configure.data_dir_is_empty(tmp_path / "empty")


# ---------------------------------------------------------------------------
# Weak and published passwords
# ---------------------------------------------------------------------------

STRONG = "Zq8-strong_password.value~123"
WEAK = ["specivo", "dev", "dev-valkey-password", "Specivo", "short-pass", "123456789012345"]


def _existing_database(tmp_path):
    data = tmp_path / "specivo-data" / "postgresql" / "18" / "docker"
    data.mkdir(parents=True)
    (data / "PG_VERSION").write_text("18\n")


@pytest.mark.parametrize("weak", WEAK)
def test_empty_data_directory_replaces_a_weak_postgres_password(configure, tmp_path, weak):
    (tmp_path / ".env").write_text(f"POSTGRES_PASSWORD={weak}\n")

    configure.main()

    new = _env_values(tmp_path / ".env")["POSTGRES_PASSWORD"]
    assert new != weak
    assert not configure.is_weak_service_password(new)


def test_empty_data_directory_replaces_even_a_strong_postgres_password(configure, tmp_path):
    """No database exists yet, so nothing depends on the old value."""
    (tmp_path / ".env").write_text(f"POSTGRES_PASSWORD={STRONG}\n")

    configure.main()

    assert _env_values(tmp_path / ".env")["POSTGRES_PASSWORD"] != STRONG


@pytest.mark.parametrize("weak", WEAK)
def test_valkey_always_replaces_a_weak_password(configure, tmp_path, weak):
    (tmp_path / ".env").write_text(f"VALKEY_PASSWORD={weak}\n")

    configure.main()

    new = _env_values(tmp_path / ".env")["VALKEY_PASSWORD"]
    assert new != weak
    assert not configure.is_weak_service_password(new)


def test_valkey_keeps_a_strong_password(configure, tmp_path):
    (tmp_path / ".env").write_text(f"VALKEY_PASSWORD={STRONG}\n")

    configure.main()

    assert _env_values(tmp_path / ".env")["VALKEY_PASSWORD"] == STRONG


def test_weak_password_of_an_existing_database_stops_a_non_interactive_run(configure, tmp_path, monkeypatch, capsys):
    _existing_database(tmp_path)
    (tmp_path / ".env").write_text("POSTGRES_PASSWORD=specivo\n")
    monkeypatch.setattr(configure, "is_interactive", lambda: False)

    with pytest.raises(SystemExit) as stop:
        configure.main()

    assert stop.value.code == 1
    out = capsys.readouterr().out
    assert "ALTER ROLE" in out
    assert "weak or published" in out
    assert (tmp_path / ".env").read_text() == "POSTGRES_PASSWORD=specivo\n"  # nothing was rewritten


def test_weak_password_of_an_existing_database_is_kept_only_when_confirmed(configure, tmp_path, monkeypatch, capsys):
    _existing_database(tmp_path)
    (tmp_path / ".env").write_text("POSTGRES_PASSWORD=specivo\n")
    monkeypatch.setattr(configure, "is_interactive", lambda: True)
    answers = {"  Keep the weak password for now?": True}
    monkeypatch.setattr(configure, "ask_yes_no", lambda prompt, default=True: answers.get(prompt, True))

    configure.main()

    assert _env_values(tmp_path / ".env")["POSTGRES_PASSWORD"] == "specivo"
    assert "ALTER ROLE" in capsys.readouterr().out


def test_declining_to_keep_a_weak_password_leaves_it_unset(configure, tmp_path, monkeypatch):
    _existing_database(tmp_path)
    (tmp_path / ".env").write_text("POSTGRES_PASSWORD=specivo\n")
    monkeypatch.setattr(configure, "is_interactive", lambda: True)
    monkeypatch.setattr(
        configure, "ask_yes_no", lambda prompt, default=True: not prompt.startswith("  Keep the weak password")
    )

    configure.main()

    values = _env_values(tmp_path / ".env")
    assert "POSTGRES_PASSWORD" not in values
    assert "# POSTGRES_PASSWORD=" in (tmp_path / ".env").read_text()


def test_configure_and_config_agree_on_the_weak_password_list(configure):
    from specivo.core import config

    assert configure.PUBLISHED_SERVICE_PASSWORDS == config.PUBLISHED_SERVICE_PASSWORDS
    assert configure.MIN_SERVICE_PASSWORD_CHARS == config.MIN_SERVICE_PASSWORD_CHARS
    assert config.DEV_SERVICE_PASSWORDS <= config.PUBLISHED_SERVICE_PASSWORDS


def test_rerun_before_the_database_exists_makes_a_new_postgres_password(configure, tmp_path):
    configure.main()
    first = _env_values(tmp_path / ".env")

    configure.main()

    second = _env_values(tmp_path / ".env")
    assert second["POSTGRES_PASSWORD"] != first["POSTGRES_PASSWORD"]
    assert second["VALKEY_PASSWORD"] == first["VALKEY_PASSWORD"]


def test_no_backup_file_with_secrets_is_left_behind(configure, tmp_path):
    (tmp_path / ".env").write_text("POSTGRES_PASSWORD=old-value-that-is-not-url:safe\nSECRET_KEY=x\n")
    data = tmp_path / "specivo-data" / "postgresql" / "18"
    data.mkdir(parents=True)
    (data / "PG_VERSION").write_text("18\n")

    configure.main()

    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith(".env")) == [".env"]
    env = (tmp_path / ".env").read_text()
    # The discarded password is kept as a comment in .env, the one file that holds secrets.
    assert "# Previous value, not used: old-value-that-is-not-url:safe" in env
    assert "POSTGRES_PASSWORD" not in _env_values(tmp_path / ".env")


def test_the_data_directory_prompt_defaults_to_the_one_in_env(configure, tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("SPECIVO_DATA_DIR=/srv/elsewhere\n")
    seen = {}

    def ask(prompt, default=""):
        seen[prompt] = default
        return default

    monkeypatch.setattr(configure, "ask", ask)
    monkeypatch.setattr(configure, "create_data_dirs", lambda path: None)
    monkeypatch.setattr(configure, "write_private", lambda path, content: None)

    configure.main()

    assert seen["Data directory"] == "/srv/elsewhere"


def test_the_rotation_steps_use_getenv_and_stop_on_error(configure):
    steps = configure.ROTATE_POSTGRES_STEPS
    assert "ON_ERROR_STOP=1" in steps
    assert "\\getenv pw POSTGRES_PASSWORD" in steps
    assert '-v "pw=' not in steps  # the password is on no command line
    assert "put the old" not in steps
