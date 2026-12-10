"""No fixed default passwords: Postgres and Valkey passwords come from ``.env``, KILL_TOKEN is checked."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from specivo.core.config import Settings, kill_token_problem
from tests.fixtures.release_bundle import (
    BUNDLE_TOOLS_MISSING,
    MAKE_BUNDLE,
    build_bundle,
    lines_that_rewrite_the_bundle,
    make_bundle_recipe,
    release_bundle_step,
    release_workflow_runs,
)

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
GOOD_KEY = "0123456789abcdef" * 8
DEV_KEY = "dev-secret-key-minimum-32-bytes-for-hs256-signing"
GOOD_KILL_TOKEN = "Zk3-x9QpL7vTn2WcRb8YhJ4mGd6FsA1e0UoIiXyBqNw"
APP_SERVICES = ("api", "celery-worker", "celery-embeddings", "celery-beat")


@pytest.fixture(autouse=True)
def _no_ambient_kill_token(monkeypatch):
    """The test suite sets a random KILL_TOKEN; these tests start from none."""
    monkeypatch.delenv("KILL_TOKEN", raising=False)
    monkeypatch.delenv("ALLOW_INSECURE_SECRET_KEY", raising=False)


def _settings(**overrides) -> Settings:
    values = {
        "database_url": "postgresql+asyncpg://u:p@localhost/db",
        "redis_url": "redis://localhost:6379/0",
        "secret_key": GOOD_KEY,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


# ---------------------------------------------------------------------------
# KILL_TOKEN
# ---------------------------------------------------------------------------


def test_kill_token_is_optional():
    assert _settings().kill_token == ""
    assert _settings(kill_token="").kill_token == ""


def test_a_strong_kill_token_is_accepted():
    assert _settings(kill_token=GOOD_KILL_TOKEN).kill_token == GOOD_KILL_TOKEN


@pytest.mark.parametrize(
    "bad",
    [
        "short",
        "test-kill-token-secret",  # published in the test bases before 0.16.0
        "test-kill-token-" + "x1y2z3" * 8,
        "change-me-" + "abcdef" * 8,
        "dev-insecure-key-change-me-in-production-please",
        "Secret-" + "q7Zk" * 12,
        "a" * 64,
        "ab" * 32,
        "31 bytes " + "z" * 22,
    ],
)
def test_weak_kill_tokens_are_refused(bad):
    with pytest.raises(ValidationError, match="KILL_TOKEN is refused"):
        _settings(kill_token=bad)


def test_the_refusal_does_not_echo_the_token():
    bad = "test-kill-token-" + "x1y2z3" * 8
    with pytest.raises(ValidationError) as exc:
        _settings(kill_token=bad)
    assert bad not in str(exc.value)


def test_kill_token_problem_names_the_reason():
    assert kill_token_problem("") == ""
    assert "shorter" in kill_token_problem("short")
    assert "placeholder" in kill_token_problem("test-kill-token-secret-" + "q" * 20)
    assert "distinct" in kill_token_problem("ab" * 32)


def test_kill_token_is_not_in_repr():
    assert GOOD_KILL_TOKEN not in repr(_settings(kill_token=GOOD_KILL_TOKEN))


def test_the_test_bases_use_a_random_token_that_passes():
    for name in ("conftest_base.py", "e2e_base.py"):
        text = (ROOT / "specivo" / "testing" / name).read_text()
        assert "test-kill-token-secret" not in text, name
        assert 'setdefault("KILL_TOKEN", secrets.token_urlsafe(48))' in text, name
    import secrets

    assert kill_token_problem(secrets.token_urlsafe(48)) == ""


def test_the_published_kill_token_is_not_anywhere_in_the_repo():
    listing = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=False)
    if listing.returncode != 0:
        pytest.skip("not a git checkout")
    hits = [
        name
        for name in listing.stdout.splitlines()
        if name != "tests/unit/test_default_secrets.py"
        and (ROOT / name).suffix in {".py", ".md", ".yml", ".example", ".toml", ".json"}
        and (ROOT / name).is_file()
        and "test-kill-token-secret" in (ROOT / name).read_text(errors="ignore")
    ]
    assert not hits


# ---------------------------------------------------------------------------
# Passwords inside DATABASE_URL and REDIS_URL
# ---------------------------------------------------------------------------

STRONG_PASSWORD = "Zq8-strong_password.value~123"


@pytest.mark.parametrize("password", ["specivo", "dev", "dev-valkey-password", "short-pass", "Password"])
def test_a_weak_password_for_the_bundled_db_is_refused(password):
    with pytest.raises(ValidationError, match="DATABASE_URL names the bundled db"):
        _settings(database_url=f"postgresql+asyncpg://specivo:{password}@db:5432/specivo")


@pytest.mark.parametrize("password", ["dev-valkey-password", "dev", "short"])
def test_a_weak_password_for_the_bundled_valkey_is_refused(password):
    with pytest.raises(ValidationError, match="REDIS_URL names the bundled valkey"):
        _settings(redis_url=f"redis://:{password}@valkey:6379/0")


def test_the_bundled_valkey_without_a_password_is_refused():
    with pytest.raises(ValidationError, match="REDIS_URL names the bundled valkey"):
        _settings(redis_url="redis://valkey:6379/0")


def test_the_refusal_does_not_echo_the_password():
    with pytest.raises(ValidationError) as exc:
        _settings(redis_url="redis://:shortpw@valkey:6379/0")
    assert "shortpw" not in str(exc.value)


def test_strong_passwords_for_the_bundled_services_are_accepted():
    settings = _settings(
        database_url=f"postgresql+asyncpg://specivo:{STRONG_PASSWORD}@db:5432/specivo",
        redis_url=f"redis://:{STRONG_PASSWORD}@valkey:6379/0",
    )
    assert settings.redis_url.endswith("@valkey:6379/0")


def test_the_check_decodes_a_percent_encoded_password():
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        _settings(database_url="postgresql+asyncpg://specivo:%73pecivo@db:5432/specivo")


@pytest.mark.parametrize(
    ("database_url", "redis_url"),
    [
        ("postgresql+asyncpg://me:specivo@db.example.com:5432/specivo", "redis://cache.example.com:6379/0"),
        ("postgresql+asyncpg://me:x@host.docker.internal:5432/mine", "redis://localhost:6380/0"),
        ("postgresql+asyncpg://specivo:specivo@localhost:5433/specivo_test", "redis://:pw@redis:6379/0"),
    ],
)
def test_your_own_database_and_cache_server_are_not_checked(database_url, redis_url):
    assert _settings(database_url=database_url, redis_url=redis_url)


def test_the_dev_overlay_passwords_pass_only_with_the_insecure_flag():
    urls = {
        "database_url": "postgresql+asyncpg://specivo:specivo@db:5432/specivo_dev",
        "redis_url": "redis://:dev-valkey-password@valkey:6379/0",
    }
    assert _settings(allow_insecure_secret_key=True, secret_key=DEV_KEY, **urls)
    with pytest.raises(ValidationError):
        _settings(**urls)


def test_the_flag_does_not_let_other_weak_passwords_through():
    with pytest.raises(ValidationError):
        _settings(
            allow_insecure_secret_key=True,
            secret_key=DEV_KEY,
            redis_url="redis://:password@valkey:6379/0",
        )


def test_a_password_with_url_characters_cannot_hide_the_host():
    """urlsplit would read `specivo:ab/c@db` as host `specivo`; SQLAlchemy reads host db, password `ab/c`."""
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        _settings(database_url="postgresql+asyncpg://specivo:ab/c@db:5432/specivo")
    with pytest.raises(ValidationError, match="REDIS_URL"):
        _settings(redis_url="redis://:ab/c@valkey:6379/0")


def test_an_unparsable_url_that_names_a_bundled_service_is_refused():
    with pytest.raises(ValidationError):
        _settings(database_url="postgresql+asyncpg://specivo:pw@db:notaport/specivo")


def test_the_dev_passwords_need_the_dev_secret_key_too():
    """A production key plus the flag must not let the old `specivo` password through."""
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        _settings(
            allow_insecure_secret_key=True,
            secret_key=GOOD_KEY,
            database_url="postgresql+asyncpg://specivo:specivo@db:5432/specivo",
        )


def test_query_arguments_cannot_hide_the_bundled_host_or_password():
    """The driver lets ?host= and ?password= override the authority part; the check follows it."""
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        _settings(
            database_url="postgresql+asyncpg://specivo:Zq8-strong_password.value~123@localhost/db?host=db&password=weak"
        )
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        _settings(database_url="postgresql+asyncpg://specivo@localhost/db?host=db")
    with pytest.raises(ValidationError, match="REDIS_URL"):
        _settings(redis_url="redis://valkey:6379/0?password=weak")


@pytest.mark.parametrize(
    "host",
    ["db,other.example.com", "other.example.com,db", "db:5432,other:5432", "DB", " db ", "other,valkey"],
)
def test_several_hosts_in_the_query_are_all_checked(host):
    url = f"postgresql+asyncpg://specivo:weak@localhost/db?host={host}"
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        _settings(database_url=url)


def test_hosts_that_are_all_external_pass_even_with_a_weak_password():
    assert _settings(database_url="postgresql+asyncpg://u:weak@localhost/db?host=a.example.com,b.example.com")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("db", ["db"]),
        (["db", "x"], ["db", "x"]),
        (("DB:5432", "[::1]:5432"), ["db", "::1"]),
        ("db:5432,[fe80::1]:5432, other ", ["db", "fe80::1", "other"]),
        ("[::1]", ["::1"]),
        ("::1", ["::1"]),
        (None, []),
        ("", []),
    ],
)
def test_the_host_option_is_normalised(value, expected):
    from specivo.core.config import _hosts_of

    assert _hosts_of(value) == expected


def test_a_list_or_tuple_host_from_the_dialect_is_checked(monkeypatch):
    """The driver can hand back a list of hosts; none of them may be the bundled service with a weak password."""
    from sqlalchemy.dialects.postgresql.asyncpg import PGDialect_asyncpg

    for hosts in (["other", "db"], ("db", "other"), "db:5432,other:5432"):
        monkeypatch.setattr(
            PGDialect_asyncpg,
            "create_connect_args",
            lambda self, url, hosts=hosts: ([], {"host": hosts, "password": "weak"}),
        )
        with pytest.raises(ValidationError, match="DATABASE_URL"):
            _settings(database_url="postgresql+asyncpg://u:weak@elsewhere/db")


def test_a_list_of_passwords_is_refused_when_any_is_weak(monkeypatch):
    from sqlalchemy.dialects.postgresql.asyncpg import PGDialect_asyncpg

    monkeypatch.setattr(
        PGDialect_asyncpg,
        "create_connect_args",
        lambda self, url: ([], {"host": "db", "password": [STRONG_PASSWORD, "weak"]}),
    )
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        _settings(database_url="postgresql+asyncpg://u:x@db/db")


def test_an_ipv6_literal_database_host_is_not_bundled():
    assert _settings(database_url="postgresql+asyncpg://u:weak@[::1]:5432/db")


def test_a_unix_socket_database_is_not_checked():
    assert _settings(database_url="postgresql+asyncpg://specivo@/specivo?host=/var/run/postgresql")


def test_the_celery_broker_url_gets_the_same_check():
    with pytest.raises(ValidationError, match="CELERY_BROKER_URL"):
        _settings(celery_broker_url="redis://:weak@valkey:6379/1")
    assert _settings(celery_broker_url=f"redis://:{STRONG_PASSWORD}@valkey:6379/1")
    assert _settings(celery_broker_url="redis://:weak@cache.example.com:6379/1")


def test_redis_url_and_broker_url_are_not_in_repr():
    settings = _settings(
        redis_url=f"redis://:{STRONG_PASSWORD}@valkey:6379/0",
        celery_broker_url=f"redis://:{STRONG_PASSWORD}@valkey:6379/1",
    )
    assert STRONG_PASSWORD not in repr(settings)
    assert STRONG_PASSWORD not in str(settings)


# ---------------------------------------------------------------------------
# The compose files
# ---------------------------------------------------------------------------

needs_compose = pytest.mark.skipif(
    shutil.which("docker") is None
    or subprocess.run(["docker", "compose", "version"], capture_output=True, check=False).returncode != 0,
    reason="needs the docker compose plugin",
)

_CLEARED = (
    "SECRET_KEY",
    "POSTGRES_PASSWORD",
    "POSTGRES_USER",
    "POSTGRES_DB",
    "VALKEY_PASSWORD",
    "MEDIA_VALKEY_PASSWORD",
    "MEDIA_REDIS_URL",
    "DATABASE_URL",
    "REDIS_URL",
    "COMPOSE_FILE",
    "COMPOSE_PROJECT_NAME",
    "COMPOSE_PROFILES",
)


def _config(tmp_path: Path, *files: str, dotenv: str = "", env: dict[str, str] | None = None):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    for name in ("docker-compose.yml", "docker-compose.dev.yml", "docker-compose.test.yml"):
        shutil.copy(ROOT / name, work / name)
    (work / ".env").write_text(dotenv)
    cmd = ["docker", "compose", "--project-directory", str(work)]
    for f in files:
        cmd += ["-f", str(work / f)]
    environ = {k: v for k, v in os.environ.items() if k not in _CLEARED}
    environ.update(env or {})
    return subprocess.run(
        [*cmd, "config", "--format", "json"], capture_output=True, text=True, env=environ, check=False
    )


def _services(result: subprocess.CompletedProcess[str]) -> dict:
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)["services"]


BASE = f"SECRET_KEY={GOOD_KEY}\nMEDIA_VALKEY_PASSWORD=media-vk-1_2\n"


@needs_compose
def test_compose_stops_without_a_postgres_password(tmp_path):
    result = _config(tmp_path, "docker-compose.yml", dotenv=BASE + "VALKEY_PASSWORD=vk\n")
    assert result.returncode != 0
    assert "POSTGRES_PASSWORD is not set" in result.stderr


@needs_compose
def test_compose_stops_without_a_valkey_password(tmp_path):
    result = _config(tmp_path, "docker-compose.yml", dotenv=BASE + "POSTGRES_PASSWORD=pg\n")
    assert result.returncode != 0
    assert "VALKEY_PASSWORD is not set" in result.stderr


@needs_compose
def test_compose_stops_on_empty_passwords(tmp_path):
    # Compose reports only the first missing variable, in an order that differs
    # between versions, so each password is checked on its own.
    result = _config(tmp_path, "docker-compose.yml", dotenv=BASE + "POSTGRES_PASSWORD=\nVALKEY_PASSWORD=vk-4_5\n")
    assert result.returncode != 0
    assert "POSTGRES_PASSWORD is not set" in result.stderr

    result = _config(tmp_path, "docker-compose.yml", dotenv=BASE + "POSTGRES_PASSWORD=pg-1_2\nVALKEY_PASSWORD=\n")
    assert result.returncode != 0
    assert "VALKEY_PASSWORD is not set" in result.stderr


@needs_compose
def test_compose_builds_both_urls_from_the_passwords(tmp_path):
    services = _services(
        _config(tmp_path, "docker-compose.yml", dotenv=BASE + "POSTGRES_PASSWORD=pg-1_2.3~x\nVALKEY_PASSWORD=vk-4_5\n")
    )
    for name in APP_SERVICES:
        env = services[name]["environment"]
        assert env["DATABASE_URL"] == "postgresql+asyncpg://specivo:pg-1_2.3~x@db:5432/specivo", name
        assert env["REDIS_URL"] == "redis://:vk-4_5@valkey:6379/0", name
    assert services["db"]["environment"]["POSTGRES_PASSWORD"] == "pg-1_2.3~x"
    assert services["valkey"]["environment"]["VALKEY_PASSWORD"] == "vk-4_5"


@needs_compose
def test_database_url_of_your_own_wins_and_needs_no_postgres_password(tmp_path):
    url = "postgresql+asyncpg://me:secret@host.docker.internal:5432/mine"
    services = _services(
        _config(tmp_path, "docker-compose.yml", dotenv=f"{BASE}DATABASE_URL={url}\nVALKEY_PASSWORD=vk\n")
    )
    for name in APP_SERVICES:
        assert services[name]["environment"]["DATABASE_URL"] == url, name
    assert services["db"]["environment"]["POSTGRES_PASSWORD"] == ""


@needs_compose
def test_redis_url_of_your_own_wins(tmp_path):
    url = "redis://:secret@cache.example.com:6379/2"
    services = _services(
        _config(
            tmp_path, "docker-compose.yml", dotenv=f"{BASE}REDIS_URL={url}\nPOSTGRES_PASSWORD=pg\nVALKEY_PASSWORD=vk\n"
        )
    )
    for name in APP_SERVICES:
        assert services[name]["environment"]["REDIS_URL"] == url, name


@needs_compose
def test_postgres_user_and_database_follow_into_the_url(tmp_path):
    dotenv = BASE + "POSTGRES_PASSWORD=pg\nVALKEY_PASSWORD=vk\nPOSTGRES_USER=alice\nPOSTGRES_DB=wiki\n"
    services = _services(_config(tmp_path, "docker-compose.yml", dotenv=dotenv))
    assert services["api"]["environment"]["DATABASE_URL"] == "postgresql+asyncpg://alice:pg@db:5432/wiki"


@needs_compose
def test_valkey_password_is_on_no_command_line(tmp_path):
    services = _services(
        _config(tmp_path, "docker-compose.yml", dotenv=BASE + "POSTGRES_PASSWORD=pg\nVALKEY_PASSWORD=vk-secret\n")
    )
    valkey = services["valkey"]
    assert "vk-secret" not in json.dumps(valkey["command"])
    assert "vk-secret" not in json.dumps(valkey["healthcheck"])
    assert "requirepass" in json.dumps(valkey["command"])


@needs_compose
def test_valkey_command_checks_the_password_and_uses_a_config_file(tmp_path):
    services = _services(
        _config(tmp_path, "docker-compose.yml", dotenv=BASE + "POSTGRES_PASSWORD=pg\nVALKEY_PASSWORD=vk-secret\n")
    )
    script = json.dumps(services["valkey"]["command"])
    assert "vk-secret" not in script
    assert "exec docker-entrypoint.sh valkey-server /tmp/valkey-auth.conf" in script
    assert "valkey-server -" not in script.replace("valkey-server /tmp", "")  # no stdin config
    assert "-._~" in script  # refuses a password the config line would misread


@needs_compose
def test_the_real_valkey_container_refuses_unauthenticated_clients(tmp_path):
    """Runs the real image: no auth is refused, the password works, and the server is not root."""
    work = tmp_path / "valkey-work"
    work.mkdir()
    shutil.copy(ROOT / "docker-compose.yml", work / "docker-compose.yml")
    password = "Vk-test_password.12345~abcdef"
    media_password = "Vk-media_password.67890~ghijkl"
    (work / ".env").write_text(
        f"SECRET_KEY={GOOD_KEY}\nPOSTGRES_PASSWORD=pg\nVALKEY_PASSWORD={password}\nMEDIA_VALKEY_PASSWORD={media_password}\n"
    )
    (work / "specivo-data" / "valkey").mkdir(parents=True)
    project = f"spvsecvk{os.getpid()}"
    base = ["docker", "compose", "-p", project, "--project-directory", str(work)]
    environ = {k: v for k, v in os.environ.items() if k not in _CLEARED}

    def run(*args, **kwargs):
        return subprocess.run([*base, *args], capture_output=True, text=True, env=environ, check=False, **kwargs)

    try:
        up = run("up", "-d", "--wait", "--wait-timeout", "60", "valkey")
        if up.returncode != 0 and "pull" in up.stderr.lower() and "denied" in up.stderr.lower():
            pytest.skip("cannot pull the valkey image")
        assert up.returncode == 0, up.stderr
        anon = run("exec", "-T", "valkey", "valkey-cli", "ping")
        assert "NOAUTH" in anon.stdout + anon.stderr
        assert "PONG" not in anon.stdout
        authed = run(
            "exec", "-T", "valkey", "sh", "-c", 'REDISCLI_AUTH="$VALKEY_PASSWORD" valkey-cli --no-auth-warning ping'
        )
        assert authed.stdout.strip() == "PONG"
        wrong = run("exec", "-T", "valkey", "valkey-cli", "-a", "wrong-password", "--no-auth-warning", "ping")
        assert "WRONGPASS" in wrong.stdout + wrong.stderr

        # The isolated media worker's user: its own keys only (``media_acl_rules``).
        def as_media(*command: str) -> str:
            done = run("exec", "-T", "valkey", "valkey-cli", "--user", "specivo-media", "--pass", media_password,
                       "--no-auth-warning", *command)  # fmt: skip
            return done.stdout + done.stderr

        assert as_media("set", "media:result:x", "1").strip() == "OK"
        assert as_media("lpush", "media", "{}").strip() == "1"
        for refused in (("get", "specivo:session:x"), ("lpush", "celery", "{}"), ("publish", "c", "x"), ("keys", "*")):
            assert "NOPERM" in as_media(*refused), refused
        user = run("exec", "-T", "valkey", "sh", "-c", "ps -o user,args | grep '[v]alkey-server \\*'")
        assert user.stdout.split()[0] == "valkey"
        logs = run("logs", "valkey").stdout + run("logs", "valkey").stderr
        assert password not in logs and media_password not in logs
    finally:
        run("down", "-v", "--remove-orphans")


@needs_compose
def test_valkey_refuses_to_start_without_a_usable_password(tmp_path):
    """The command exits before the server starts when the value is empty or has unsafe characters."""
    import re

    services = _services(
        _config(tmp_path, "docker-compose.yml", dotenv=BASE + "POSTGRES_PASSWORD=pg\nVALKEY_PASSWORD=vk\n")
    )
    script = services["valkey"]["command"][2]
    assert re.search(r'case "\$\$?VALKEY_PASSWORD" in\s+""\|', script)
    assert script.index("exit 1") < script.index("exec docker-entrypoint.sh")


@needs_compose
def test_dev_overlay_uses_explicit_dev_passwords(tmp_path):
    services = _services(
        _config(
            tmp_path,
            "docker-compose.yml",
            "docker-compose.dev.yml",
            env={
                "SECRET_KEY": "dev",
                "POSTGRES_PASSWORD": "dev",
                "VALKEY_PASSWORD": "dev",
                "MEDIA_VALKEY_PASSWORD": "dev",
            },
        )
    )
    for name in APP_SERVICES:
        env = services[name]["environment"]
        assert env["DATABASE_URL"].startswith("postgresql+asyncpg://specivo:specivo@db:5432/"), name
        assert env["REDIS_URL"] == "redis://:dev-valkey-password@valkey:6379/0", name
    assert services["db"]["environment"]["POSTGRES_PASSWORD"] == "specivo"
    assert services["valkey"]["environment"]["VALKEY_PASSWORD"] == "dev-valkey-password"


@needs_compose
def test_the_makefile_dev_command_satisfies_the_required_variables():
    text = (ROOT / "Makefile").read_text()
    match = re.search(r"^DEV_COMPOSE = (.*)$", text, re.MULTILINE)
    assert match
    for name in ("SECRET_KEY=", "POSTGRES_PASSWORD=", "VALKEY_PASSWORD="):
        assert name in match.group(1)


def test_test_stack_ports_are_loopback_only():
    config = yaml.safe_load((ROOT / "docker-compose.test.yml").read_text())
    for name, service in config["services"].items():
        for port in service["ports"]:
            assert port.startswith("127.0.0.1:"), (name, port)


def test_no_compose_file_keeps_a_default_password():
    for name in ("docker-compose.yml",):
        text = (ROOT / name).read_text()
        assert ":-specivo}@" not in text
        assert "specivo:specivo@" not in text
        assert "POSTGRES_PASSWORD:-specivo" not in text


def test_env_example_asks_for_the_passwords_and_ships_none():
    lines = (ROOT / ".env.example").read_text().splitlines()
    assert "POSTGRES_PASSWORD=" in lines
    assert "VALKEY_PASSWORD=" in lines
    assert not any(line.startswith("DATABASE_URL=") for line in lines)
    assert not any(line.startswith("REDIS_URL=") for line in lines)


def test_env_files_with_secrets_are_ignored_by_git_and_docker():
    gitignore = (ROOT / ".gitignore").read_text().splitlines()
    dockerignore = (ROOT / ".dockerignore").read_text().splitlines()
    for lines in (gitignore, dockerignore):
        assert ".env" in lines
        assert ".env.*" in lines
        assert "!.env.example" in lines


@pytest.mark.skipif(BUNDLE_TOOLS_MISSING, reason="sh or tar is not installed")
@pytest.mark.parametrize("signed", [False, True], ids=["make-bundle", "release"])
def test_the_release_bundle_takes_only_the_example_env_file(tmp_path, signed):
    files = build_bundle(tmp_path, signed=signed)
    env_files = {name for name in files if Path(name).name.startswith(".env")}
    assert env_files == {".env.example"}


def test_the_bundle_script_names_no_env_file_but_the_example():
    script = (ROOT / MAKE_BUNDLE).read_text()
    assert set(re.findall(r"\.env[\w.-]*", script)) == {".env.example"}


def test_the_release_workflow_and_make_bundle_copy_no_bundle_files_themselves():
    """Both call the shared script, so neither can add a file such as ``.env`` beside it."""
    for recipe in (release_bundle_step(), make_bundle_recipe()):
        assert MAKE_BUNDLE in recipe
        assert not re.search(r"\bcp\b", recipe), recipe
        assert ".env" not in recipe, recipe


def test_nothing_rewrites_the_bundle_after_the_script_built_it():
    """A later step (``tar -rf ... .env``) could still slip a file into the finished tarball."""
    workflow_runs = "\n".join(release_workflow_runs())
    assert set(re.findall(r"\.env[\w.-]*", workflow_runs)) <= {".env.example"}
    assert lines_that_rewrite_the_bundle(workflow_runs) == []
    assert lines_that_rewrite_the_bundle((ROOT / "Makefile").read_text()) == []


@pytest.mark.skipif(BUNDLE_TOOLS_MISSING, reason="sh or tar is not installed")
def test_bundle_check_pins_the_exact_file_list():
    """``make bundle-check`` lists every bundle file by hand, so a stray file of any name fails it."""
    result = subprocess.run(
        ["sh", str(ROOT / "scripts" / "check-bundle.sh")], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
