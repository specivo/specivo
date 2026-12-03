#!/usr/bin/env python3
"""Specivo interactive setup script.

Creates .env (every setting, including the generated SECRET_KEY), the data
directory structure, and a one-time bootstrap file for the initial admin user.

Requirements: Python 3.10+ (stdlib only — no third-party packages).

Usage:
    python scripts/configure.py        # interactive
    make configure                     # same thing via Makefile
"""

from __future__ import annotations

import getpass
import json
import os
import re
import secrets
import sys
from pathlib import Path

BANNER = r"""
 ____                  _
/ ___| _ __   ___  ___(_)_   _____
\___ \| '_ \ / _ \/ __| \ \ / / _ \
 ___) | |_) |  __/ (__| |\ V / (_) |
|____/| .__/ \___|\___|_| \_/ \___/
      |_|

  Setup wizard
"""

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def ask(prompt: str, default: str = "") -> str:
    """Prompt for input with a default value."""
    suffix = f" [{default}]" if default else ""
    value = input(f"{prompt}{suffix}: ").strip()
    return value or default


def ask_yes_no(prompt: str, default: bool = True) -> bool:
    """Prompt for a yes/no answer."""
    hint = "Y/n" if default else "y/N"
    value = input(f"{prompt} [{hint}]: ").strip().lower()
    if not value:
        return default
    return value in ("y", "yes")


def ask_password(prompt: str, min_length: int = 8) -> str:
    """Prompt for a password with confirmation."""
    while True:
        pw = getpass.getpass(f"{prompt}: ")
        if len(pw) < min_length:
            print(f"  Password must be at least {min_length} characters.")
            continue
        pw2 = getpass.getpass("  Confirm password: ")
        if pw != pw2:
            print("  Passwords do not match.")
            continue
        return pw


# docker-compose.override.yml, which Compose reads next to docker-compose.yml. A bundled
# service with a profile nobody turns on is not started, so with your own database or
# cache server the empty bundled one does not run (or restart-loop) beside it.
OVERRIDE_NAME = "docker-compose.override.yml"
_OVERRIDE_MARKER = "# Written by scripts/configure.py"
BUNDLED_SERVICE_PROFILES = {"db": "bundled-db", "valkey": "bundled-valkey"}


def override_for(services: list[str]) -> str:
    """The override that turns the bundled *services* off."""
    lines = [
        _OVERRIDE_MARKER + ": Specivo uses your own server for these, so the bundled ones do not start.",
        "# To use the bundled ones again, remove this file (or the service's lines). Once you",
        "# add lines of your own, make configure leaves the file to you.",
        "services:",
    ]
    for service in services:
        lines += [f"  {service}:", f"    profiles: [{BUNDLED_SERVICE_PROFILES[service]}]"]
    return "\n".join(lines) + "\n"


def write_service_override(project_root: Path, services: list[str]) -> str:
    """Turn the unused bundled *services* off in docker-compose.override.yml; return what was done.

    A file this script wrote is replaced (or removed when nothing is to be turned off).
    Someone else's file is never touched: the lines to add are returned instead.
    """
    path = project_root / OVERRIDE_NAME
    # Ours only while it is exactly what this script writes: the guide has people add
    # their own lines (a CA file mount, say), and those must never be lost.
    ours = path.exists() and path.read_text(encoding="utf-8") in {
        override_for(chosen) for chosen in (["db"], ["valkey"], ["db", "valkey"])
    }
    if path.exists() and not ours:
        if not services:
            return ""
        return (
            f"{OVERRIDE_NAME} already exists and was left as it is. So that the bundled "
            f"{' and '.join(services)} do not start, add:\n\n{override_for(services)}"
        )
    if not services:
        if ours:
            path.unlink()
            return f"Removed {path}: the bundled services start again."
        return ""
    path.write_text(override_for(services), encoding="utf-8")
    return f"Written: {path} (the bundled {' and '.join(services)} will not start)"


def write_private(path: Path, content: str) -> None:
    """Write *content* to *path* so that only its owner can read it.

    These files hold the database password, ``SECRET_KEY`` and the first
    admin's password. The file is created with mode 0600 instead of being
    narrowed after the write, so the secrets are never readable by other
    users, not even briefly; an existing file is narrowed before it is
    rewritten. Windows has no such mode bits and keeps its default ACL.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        if os.name != "nt":
            os.fchmod(fh.fileno(), 0o600)
        fh.write(content)


# SECRET_KEY values that are placeholders or published in the source; the app
# refuses them (see ``is_public_secret_key`` in specivo/core/config.py).
PUBLIC_KEY_PREFIXES = (
    "dev-insecure",
    "dev-secret-key",
    "change-me",
    "changeme",
    "ci-test-secret",
    "a-long-random-string",
    "any-string-of-at-least",
)
MIN_SECRET_KEY_BYTES = 32
MIN_DISTINCT_KEY_CHARS = 8


def read_env_value(path: Path, key: str) -> str:
    """Return the value of ``key`` in an env file, or "" when it is not set."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    value = ""
    for line in lines:
        name, sep, rest = line.partition("=")
        if sep and name.strip().removeprefix("export ").strip() == key:
            value = rest.strip().strip("\"'")
    return value


def existing_secret_key(*paths: Path) -> str:
    """Return the SECRET_KEY already in use, if any of ``paths`` holds a usable one.

    A new key signs everyone out and makes the secrets stored encrypted (single
    sign-on client secrets and the like) unreadable, so a re-run keeps the key.
    """
    for path in paths:
        value = read_env_value(path, "SECRET_KEY")
        if is_usable_secret_key(value):
            return value
    return ""


def is_usable_secret_key(value: str) -> bool:
    """True for a value worth keeping: long enough, not a placeholder, not a repeated character."""
    return (
        len(value.encode()) >= MIN_SECRET_KEY_BYTES
        and not value.lower().startswith(PUBLIC_KEY_PREFIXES)
        and len(set(value)) >= MIN_DISTINCT_KEY_CHARS
    )


# Passwords go into URLs (DATABASE_URL, REDIS_URL) without encoding, so a password
# may hold only characters that mean nothing in a URL. Generated ones always do.
_URL_SAFE_PASSWORD = re.compile(r"[A-Za-z0-9._~-]+")


def is_url_safe_password(value: str) -> bool:
    """True for a non-empty password made only of letters, digits and ``-._~``."""
    return _URL_SAFE_PASSWORD.fullmatch(value) is not None


# Passwords that are too short or published (see PUBLISHED_SERVICE_PASSWORDS in
# specivo/core/config.py, which a test keeps equal to this copy).
MIN_SERVICE_PASSWORD_CHARS = 16
PUBLISHED_SERVICE_PASSWORDS = frozenset(
    {
        "specivo",
        "dev",
        "dev-valkey-password",
        "password",
        "passw0rd",
        "changeme",
        "change-me",
        "postgres",
        "valkey",
        "redis",
        "secret",
        "test",
        "admin",
        "123456",
    }
)


def is_weak_service_password(value: str) -> bool:
    """True for a password that is empty, shorter than 16 characters or a published value."""
    return len(value) < MIN_SERVICE_PASSWORD_CHARS or value.lower() in PUBLISHED_SERVICE_PASSWORDS


def is_usable_service_password(value: str) -> bool:
    """True for a password worth keeping: strong, and safe to put in a URL."""
    return is_url_safe_password(value) and not is_weak_service_password(value)


def is_interactive() -> bool:
    """True when a person answers the prompts (standard input is a terminal)."""
    return sys.stdin.isatty()


def new_password() -> str:
    """A random password that is safe in a URL and on a command line (43 characters)."""
    return secrets.token_urlsafe(32)


def data_dir_is_empty(path: Path) -> bool:
    """True when ``path`` is missing or holds nothing; an unreadable directory counts as holding data."""
    try:
        return not any(path.iterdir())
    except FileNotFoundError:
        return True
    except OSError:
        return False


# One shell line, kept apart so the text below stays readable.
_PSQL_LINE = (
    "docker compose exec -T db sh -c 'psql -X -v ON_ERROR_STOP=1 -U \"$POSTGRES_USER\" -d \"$POSTGRES_DB\"' <<'SQL'"
)
ROTATE_POSTGRES_STEPS = f"""
  The password of the database in the data directory is weak or published. To rotate it:
    1. Delete the old POSTGRES_PASSWORD line from .env and append a generated one:
         printf '\\nPOSTGRES_PASSWORD=%s\\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> .env
    2. Start only the database and change the password inside it:
         docker compose up -d --wait db
         {_PSQL_LINE}
         \\getenv role POSTGRES_USER
         \\getenv pw POSTGRES_PASSWORD
         SET log_min_error_statement = panic;
         ALTER ROLE :"role" PASSWORD :'pw';
         SQL
    3. docker compose up -d
  Specivo refuses to start with a weak password for the bundled database.
  The full steps are in 'Upgrading to 0.16.0' in the upgrade guide.
"""


def choose_postgres_password(env_path: Path, postgres_dir: Path) -> tuple[str, str]:
    """Return ``(password, how)`` for the bundled PostgreSQL.

    PostgreSQL applies ``POSTGRES_PASSWORD`` only when it first creates its data
    directory, so:

    - an empty or missing directory gets a new random password, whatever ``.env``
      holds: no database exists yet that depends on the old value;
    - a directory that holds a database keeps the password ``.env`` has when it is
      strong and safe in a URL;
    - a weak or published password of an existing database (``specivo`` from before
      0.16.0, say) is kept only when the operator confirms it; with nobody to ask,
      the script stops with a non-zero status. The steps to rotate it are printed;
    - an existing database whose password ``.env`` does not know gets none: a new
      one would not match it (``("", "unknown")``).
    """
    existing = read_env_value(env_path, "POSTGRES_PASSWORD")
    if data_dir_is_empty(postgres_dir):
        return new_password(), "generated"
    if not existing:
        return "", "unknown"
    if not is_url_safe_password(existing):
        return "", "unusable"
    if is_usable_service_password(existing):
        return existing, "kept the one already in use"
    print(ROTATE_POSTGRES_STEPS)
    if not is_interactive():
        print("  Not a terminal, so nothing is written. Rotate the password, then run this again.")
        sys.exit(1)
    if ask_yes_no("  Keep the weak password for now?", default=False):
        return existing, "kept (weak, rotate it)"
    return "", "weak, not kept"


def quote_env_value(value: str) -> str:
    """Quote a value for .env when it holds characters compose would read differently."""
    if re.fullmatch(r"[A-Za-z0-9_.,:/@+=~-]+", value):
        return value
    return "'" + value.replace("'", "") + "'"


def choose_secret_key(env_path: Path, legacy_env_local_path: Path) -> str:
    """Return the SECRET_KEY already in use, or "" when a new one must be generated."""
    # Before 0.16.0 `make up` used the key in .env.local over the one in .env, and a plain
    # `docker compose` used .env. When both hold a different usable key, keep the .env.local
    # one (the documented way to start) and say so.
    key_in_env = existing_secret_key(env_path)
    key_in_env_local = existing_secret_key(legacy_env_local_path)
    if key_in_env and key_in_env_local and key_in_env != key_in_env_local:
        print(
            "\n  Warning: .env and .env.local hold different SECRET_KEY values. Keeping the one in "
            ".env.local, which `make up` used. If the stack was started with plain `docker compose`, "
            "compare hashes first: see 'SECRET_KEY now lives in .env' in the upgrade guide."
        )
    return key_in_env_local or key_in_env


def create_data_dirs(data_dir: Path) -> None:
    """Create the data directory structure."""
    dirs = [
        "postgresql",
        "valkey",
        "attachments",
        "themes",
        "models",
        "logs/nginx",
        "logs/app",
    ]
    for d in dirs:
        (data_dir / d).mkdir(parents=True, exist_ok=True)


def main() -> None:  # noqa: C901, PLR0912, PLR0915
    print(BANNER)

    # Check for existing configuration.
    env_path = PROJECT_ROOT / ".env"
    legacy_env_local_path = PROJECT_ROOT / ".env.local"  # read before 0.16.0
    if env_path.exists():  # noqa: SIM102
        if not ask_yes_no("Existing .env found. Overwrite?", default=False):
            print("Aborted.")
            sys.exit(0)

    # ---- Instance name ----
    print("\n--- Instance name ---")
    print("  Used as container prefix. Set different names to run")
    print("  multiple instances side by side (e.g. specivo-hr, specivo-dev).")
    instance_name = ask("Instance name", "specivo")

    # ---- Admin user ----
    print("\n--- Admin account ---")
    admin_login = ask("Admin username", "admin")
    admin_email = ask("Admin email", "admin@localhost")
    admin_password = ask_password("Admin password")

    # ---- Infrastructure mode ----
    print("\n--- Infrastructure ---")
    use_bundled_db = ask_yes_no("Use bundled PostgreSQL (Docker container)?", default=True)
    use_bundled_valkey = ask_yes_no("Use bundled Valkey (Docker container, Redis protocol)?", default=True)

    database_url = ""
    pg_db = "specivo"
    pg_user = "specivo"

    if not use_bundled_db:
        print("\n  Provide your PostgreSQL connection URL.")
        print("  Format: postgresql+asyncpg://user:pass@host:5432/dbname")
        database_url = ask("DATABASE_URL")
        if not database_url.startswith("postgresql"):
            print("  Warning: URL should start with 'postgresql+asyncpg://'")

    redis_url = ""
    if not use_bundled_valkey:
        redis_url = ask("REDIS_URL", "redis://localhost:6379/0")

    # ---- Mailhog ----
    use_mailhog = ask_yes_no("Enable local email testing (Mailhog)?", default=False)

    # ---- Port and data directory ----
    print("\n--- Network & storage ---")
    port = ask("External port", "9933")
    data_dir_str = ask("Data directory", read_env_value(env_path, "SPECIVO_DATA_DIR") or "./specivo-data")
    data_dir = Path(data_dir_str)

    # ---- Secret key: keep the one in use, otherwise generate one ----
    secret_key = choose_secret_key(env_path, legacy_env_local_path)
    kept_secret_key = bool(secret_key)
    if not secret_key:
        secret_key = secrets.token_hex(64)

    # ---- Passwords of the bundled services ----
    root_data_dir = data_dir if data_dir.is_absolute() else PROJECT_ROOT / data_dir
    pg_password, pg_how = "", ""
    old_pg_password = read_env_value(env_path, "POSTGRES_PASSWORD")
    if use_bundled_db:
        pg_password, pg_how = choose_postgres_password(env_path, root_data_dir / "postgresql")
    valkey_password = read_env_value(env_path, "VALKEY_PASSWORD")
    kept_valkey_password = is_usable_service_password(valkey_password)
    if not kept_valkey_password:
        valkey_password = new_password()  # Valkey applies it at every start, so a new one is always safe
    media_valkey_password = read_env_value(env_path, "MEDIA_VALKEY_PASSWORD")
    if not is_usable_service_password(media_valkey_password) or media_valkey_password == valkey_password:
        media_valkey_password = new_password()  # also applied at every start

    # ---- Build COMPOSE_PROFILES ----
    profiles: list[str] = []
    if use_mailhog:
        profiles.append("mailhog")

    # ---- CORS origins ----
    cors_origins = json.dumps([f"http://localhost:{port}"])

    # ---- SMTP settings for mailhog ----
    smtp_lines = ""
    if use_mailhog:
        smtp_lines = "\n# Mailhog (local email testing)\nSMTP_HOST=mailhog\nSMTP_PORT=1025\nSMTP_TLS=false\n"

    # ---- Create data directories ----
    create_data_dirs(PROJECT_ROOT / data_dir if not data_dir.is_absolute() else data_dir)

    # ---- Write .env ----
    env_content = f"""# Specivo configuration — generated by configure.py
# Re-run 'make configure' or 'python scripts/configure.py' to regenerate.

# Instance name (container prefix — unique per instance)
COMPOSE_PROJECT_NAME={instance_name}
"""
    if profiles:
        env_content += f"""
# Docker Compose profiles
COMPOSE_PROFILES={",".join(profiles)}
"""

    env_content += f"""
# External port
SPECIVO_PORT={port}

# Data directory (all persistent data, logs, themes)
SPECIVO_DATA_DIR={data_dir_str}

# Image version (use 'latest' or pin to a release tag)
SPECIVO_VERSION=latest

# Secret key: signs sign-in tokens and encrypts the secrets Specivo stores.
# Keep it private and never change it on a running install: a new key signs
# everyone out and makes stored secrets (single sign-on client secrets and the
# like) unreadable. Back it up with the database.
SECRET_KEY={quote_env_value(secret_key)}

# Database
"""
    if use_bundled_db:
        if pg_password:
            env_content += f"""# Bundled PostgreSQL. docker-compose.yml builds DATABASE_URL from these.
# PostgreSQL sets the password only when it first creates the data directory;
# changing it here later does not change it in the database (see the upgrade guide).
POSTGRES_DB={pg_db}
POSTGRES_USER={pg_user}
POSTGRES_PASSWORD={quote_env_value(pg_password)}
"""
        else:
            env_content += f"""# Bundled PostgreSQL. The data directory already holds a database, so a new password
# would not match it. Set POSTGRES_PASSWORD to the one that database uses (see
# "Upgrading to 0.16.0" in the upgrade guide), then run docker compose up -d.
# docker compose stops with a message until it is set.
POSTGRES_DB={pg_db}
POSTGRES_USER={pg_user}
# POSTGRES_PASSWORD=
"""
            if old_pg_password:
                env_content += f"# Previous value, not used: {old_pg_password}\n"
    else:
        env_content += f"""DATABASE_URL={database_url}
"""

    env_content += f"""
# Valkey (Redis protocol). The bundled server asks for this password; docker-compose.yml
# builds REDIS_URL from it. It is not used when REDIS_URL names your own server.
VALKEY_PASSWORD={quote_env_value(valkey_password)}
# The isolated media worker's own Valkey user (specivo-media), limited to its queue and
# media:* keys. The bundled server creates it with this password at every start.
MEDIA_VALKEY_PASSWORD={quote_env_value(media_valkey_password)}
"""
    if redis_url:
        env_content += f"REDIS_URL={redis_url}\n"

    env_content += f"""
# Application
DEBUG=false
REGISTRATION_MODE=open
CAPTCHA_ENABLED=false
CORS_ORIGINS={cors_origins}
{smtp_lines}"""

    write_private(env_path, env_content.strip() + "\n")
    print(f"\n  Written: {env_path}")
    unused = [name for name, bundled in (("db", use_bundled_db), ("valkey", use_bundled_valkey)) if not bundled]
    override_note = write_service_override(PROJECT_ROOT, unused)
    if override_note:
        print("  " + override_note.replace("\n", "\n  "))

    print(f"  SECRET_KEY     : {'kept the one already in use' if kept_secret_key else 'generated'}")
    if use_bundled_db:
        print(f"  Postgres pass  : {pg_how if pg_password else 'NOT SET, see below'}")
    print(f"  Valkey pass    : {'kept the one already in use' if kept_valkey_password else 'generated'}")
    if use_bundled_db and not pg_password:
        print(
            "\n  The data directory already holds a database, and .env has no usable POSTGRES_PASSWORD for it."
            "\n  Set POSTGRES_PASSWORD in .env to the password that database uses before starting; see "
            "'Upgrading to 0.16.0' in the upgrade guide."
        )
    if legacy_env_local_path.exists():
        print(
            f"\n  Note: {legacy_env_local_path.name} is no longer read. Move any other lines you "
            "need into .env, then remove it."
        )

    # ---- Write bootstrap file ----
    bootstrap_dir = PROJECT_ROOT / data_dir if not data_dir.is_absolute() else data_dir
    bootstrap_path = bootstrap_dir / ".bootstrap.json"
    bootstrap_data = {
        "login": admin_login,
        "email": admin_email,
        "password": admin_password,
    }
    write_private(bootstrap_path, json.dumps(bootstrap_data, indent=2) + "\n")
    print(f"  Written: {bootstrap_path} (will be deleted after first start)")

    # ---- Summary ----
    print("\n" + "=" * 50)
    print("  Configuration complete!")
    print("=" * 50)
    print(f"""
  Instance name  : {instance_name}
  Data directory : {data_dir_str}
  Port           : {port}
  PostgreSQL     : {"bundled (Docker)" if use_bundled_db else "external"}
  Valkey         : {"bundled (Docker)" if use_bundled_valkey else "external"}
  Mailhog        : {f"enabled (port {8025})" if use_mailhog else "disabled"}
  Admin user     : {admin_login}
""")

    # ---- Next steps ----
    if os.name == "nt":
        print("  Next steps (Windows):")
        print("    docker compose up -d")
        print(f"    Open http://localhost:{port}/")
    else:
        print("  Next steps:")
        print("    docker compose up -d")
        print(f"    Open http://localhost:{port}/")

    print()


if __name__ == "__main__":
    main()
