"""Seal external system secrets apart from their settings; keep credential history past a system or agent.

Create Date: 2026-12-18
Revision ID: 0160
Revises: 0159

**external_systems.** Adds ``config_secrets_encrypted`` (text, NULL) and
``secret_names`` (text[], default empty). From now on the API takes a system's
settings (``config``, refused when it holds a secret) and its secrets apart
(``specivo.services.external_system_config``). Each existing row's ``config``
is checked with a frozen copy of that check, and every entry it would refuse
moves into the sealed secrets (``secret_box``, purpose
``external-system-config``, from ``SECRET_KEY``):

- a key whose name says secret: its value, whole;
- a list holding anything secret: the whole list;
- a string that looks secret (URL user info or a secret query parameter, a
  webhook URL, ``Bearer``/``Basic``, a PEM block, ``password=``);
- a ``config`` that is not an object: all of it.

Each moved entry is named by its dotted path (made unique) and remembers that
path, and whether it was JSON other than a string, so the downgrade puts every
value back exactly where it was. A row with nothing to move is left as it is.
The downgrade reads every sealed row before it changes anything, and stops
with an error, changing nothing, when ``SECRET_KEY`` differs from the
upgrade's. Secrets registered after the upgrade go back as top-level keys.

**credential_audit_logs.** Adds ``system_name`` (varchar 255) and
``agent_login`` (varchar 100), filled from the row's system and agent in one
UPDATE, so the upgrade rewrites the table once. ``system_id`` and
``agent_user_id`` become nullable with ``ON DELETE SET NULL`` (were
``CASCADE``): deleting a system or an agent keeps its credential history. The
downgrade deletes the rows whose system or agent is gone (the old schema has no
place for them; its CASCADE would have deleted them) and restores the rest.

**issued_credentials.** ``ix_issued_credentials_token_hash`` becomes UNIQUE.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op
from specivo.core import secret_box

revision = "0160"
down_revision = "0159"
branch_labels = None
depends_on = None

_PURPOSE = "external-system-config"
_TOKEN_INDEX = "ix_issued_credentials_token_hash"  # noqa: S105 - an index name
_FKS = {
    "system_id": ("external_systems", "credential_audit_logs_system_id_fkey"),
    "agent_user_id": ("users", "credential_audit_logs_agent_user_id_fkey"),
}

# --- The check of ``specivo.services.external_system_config`` as of 0160, frozen. ---------------------
_SECRET_WORDS = frozenset(
    [
        "token",
        "tokens",
        "secret",
        "secrets",
        "password",
        "passwords",
        "passwd",
        "pass",
        "passphrase",
        "pwd",
        "credential",
        "credentials",
        "private",
        "auth",
        "authorization",
        "key",
        "keys",
        "apikey",
        "cookie",
        "cookies",
        "signature",
        "bearer",
        "jwt",
        "dsn",
        "pem",
        "webhook",
        "webhooks",
        "hmac",
        "seed",
        "otp",
        "salt",
        "conn",
    ]
)
_SECRET_SUFFIXES = ("token", "secret", "password", "passwd", "apikey", "privatekey")
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_URL = re.compile(r"[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_SECRET_VALUE = re.compile(r"^\s*(bearer|basic)\s|-----BEGIN|\b(password|pwd)\s*=", re.IGNORECASE)
_WEBHOOK_URL = re.compile(
    r"hooks\.slack\.com/|discord(app)?\.com/api/webhooks/|webhook\.office\.com/|outlook\.office\.com/webhook",
    re.IGNORECASE,
)
_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9_.\-\[\]#]")


def _secret_name(name: str) -> bool:
    words = [w.lower() for w in _WORD.findall(name)]
    return any(w in _SECRET_WORDS or w.endswith(_SECRET_SUFFIXES) for w in words)


def _secret_value(value: str) -> bool:
    if _SECRET_VALUE.search(value):
        return True
    if not _URL.match(value.strip()):
        return False
    if _WEBHOOK_URL.search(value):
        return True
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return True
    return "@" in parts.netloc or any(_secret_name(n) for n, _ in parse_qsl(parts.query, keep_blank_values=True))


def _has_secret(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_secret_name(str(k)) or _has_secret(v) for k, v in value.items())
    if isinstance(value, list):
        return any(_has_secret(v) for v in value)
    return isinstance(value, str) and _secret_value(value)


# --- Moving entries out and back -------------------------------------------------------------------------


def _extract(config: dict[str, Any], path: list[str], moved: list[tuple[list[str], Any]]) -> dict[str, Any]:
    """*config* without its secret entries; each moved entry is appended to *moved* with its path."""
    kept: dict[str, Any] = {}
    for name, value in config.items():
        here = [*path, name]
        if _secret_name(name) or (not isinstance(value, dict) and _has_secret(value)):
            moved.append((here, value))
        elif isinstance(value, dict):
            kept[name] = _extract(value, here, moved)
        else:
            kept[name] = value
    return kept


def _split(config: Any) -> tuple[dict[str, Any], dict[str, str], dict[str, dict[str, Any]]]:
    """(the config kept, the secrets by name, each secret's origin: path and whether it was JSON)."""
    moved: list[tuple[list[str], Any]] = []
    kept = _extract(config, [], moved) if isinstance(config, dict) else {}
    if not isinstance(config, dict):
        moved.append(([], config))
    secrets: dict[str, str] = {}
    origins: dict[str, dict[str, Any]] = {}
    for path, value in moved:
        base = _NAME_UNSAFE.sub("_", ".".join(path) or "config")[:190]
        name, n = base, 1
        while name in secrets:
            n += 1
            name = f"{base}#{n}"
        is_json = not isinstance(value, str)
        secrets[name] = json.dumps(value) if is_json else value
        origins[name] = {"path": path, "json": is_json}
    return kept, secrets, origins


def _put(config: Any, path: list[str], value: Any) -> Any:
    if not path:
        return value
    node = config
    for name in path[:-1]:
        node = node.setdefault(name, {})
    node[path[-1]] = value
    return config


def _restore(config: Any, blob: dict[str, Any]) -> Any:
    origins = blob.get("origins", {})
    for name, value in blob["secrets"].items():
        origin = origins.get(name, {"path": [name], "json": False})
        config = _put(config, origin["path"], json.loads(value) if origin["json"] else value)
    return config


# --- Steps -----------------------------------------------------------------------------------------------


def _seal_configs() -> None:
    bind = op.get_bind()
    for system_id, config in bind.execute(sa.text("SELECT id, config FROM external_systems ORDER BY id")).all():
        kept, secrets, origins = _split(config)
        if not secrets:
            continue
        blob = json.dumps({"secrets": secrets, "origins": origins}, separators=(",", ":"))
        bind.execute(
            sa.text(
                "UPDATE external_systems SET config = CAST(:c AS jsonb), config_secrets_encrypted = :s,"
                " secret_names = :n WHERE id = :i"
            ),
            {"c": json.dumps(kept), "s": secret_box.encrypt(blob, _PURPOSE), "n": sorted(secrets), "i": system_id},
        )


def _unseal_configs() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT id, config, config_secrets_encrypted FROM external_systems"
            " WHERE config_secrets_encrypted IS NOT NULL ORDER BY id"
        )
    ).all()
    # Read every row before writing any, so a different SECRET_KEY stops the downgrade before it changes data.
    blobs = [(i, c, json.loads(secret_box.decrypt(s, _PURPOSE))) for i, c, s in rows]
    for system_id, config, blob in blobs:
        bind.execute(
            sa.text("UPDATE external_systems SET config = CAST(:c AS jsonb) WHERE id = :i"),
            {"c": json.dumps(_restore(config, blob)), "i": system_id},
        )


def _drop_fk(column: str) -> None:
    # Constraints kept PostgreSQL's default names since 0001; look them up rather than trust that.
    names = op.get_bind().execute(
        sa.text(
            "SELECT conname FROM pg_constraint WHERE conrelid = 'credential_audit_logs'::regclass"
            " AND contype = 'f' AND conkey = ARRAY[(SELECT attnum FROM pg_attribute"
            " WHERE attrelid = 'credential_audit_logs'::regclass AND attname = :c)]::smallint[]"
        ),
        {"c": column},
    )
    for (name,) in names:
        op.drop_constraint(name, "credential_audit_logs", type_="foreignkey")


def _set_fks(*, nullable: bool, ondelete: str) -> None:
    for column, (table, name) in _FKS.items():
        _drop_fk(column)
        op.alter_column("credential_audit_logs", column, nullable=nullable)
        op.create_foreign_key(name, "credential_audit_logs", table, [column], ["id"], ondelete=ondelete)


def upgrade() -> None:
    op.add_column("external_systems", sa.Column("config_secrets_encrypted", sa.Text(), nullable=True))
    op.add_column(
        "external_systems",
        sa.Column("secret_names", postgresql.ARRAY(sa.Text()), nullable=False, server_default=sa.text("'{}'")),
    )
    _seal_configs()

    op.add_column("credential_audit_logs", sa.Column("system_name", sa.String(255), nullable=True))
    op.add_column("credential_audit_logs", sa.Column("agent_login", sa.String(100), nullable=True))
    op.execute(
        "UPDATE credential_audit_logs l SET system_name = s.name, agent_login = u.login"
        " FROM external_systems s, users u WHERE s.id = l.system_id AND u.id = l.agent_user_id"
    )
    op.alter_column("credential_audit_logs", "system_name", nullable=False)
    op.alter_column("credential_audit_logs", "agent_login", nullable=False)
    _set_fks(nullable=True, ondelete="SET NULL")

    op.drop_index(_TOKEN_INDEX, table_name="issued_credentials")
    op.create_index(_TOKEN_INDEX, "issued_credentials", ["token_hash"], unique=True)


def downgrade() -> None:
    _unseal_configs()  # first: a different SECRET_KEY stops the downgrade before anything else changes
    op.drop_column("external_systems", "secret_names")
    op.drop_column("external_systems", "config_secrets_encrypted")

    op.drop_index(_TOKEN_INDEX, table_name="issued_credentials")
    op.create_index(_TOKEN_INDEX, "issued_credentials", ["token_hash"])

    op.execute("DELETE FROM credential_audit_logs WHERE system_id IS NULL OR agent_user_id IS NULL")
    _set_fks(nullable=False, ondelete="CASCADE")
    op.drop_column("credential_audit_logs", "agent_login")
    op.drop_column("credential_audit_logs", "system_name")
