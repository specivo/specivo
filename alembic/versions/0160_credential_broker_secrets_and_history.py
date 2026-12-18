"""Seal external system secrets, keep credential history past a system's deletion, unique token hashes.

Create Date: 2026-12-18
Revision ID: 0160
Revises: 0159

**external_systems.** ``config_secrets_encrypted`` (text, NULL) is added. Every
row's ``config`` is split by the naming rule of
``specivo.services.external_system_config`` (frozen below, so a later change
of the rule does not change what this migration did): the values under keys
whose name says secret (``token``, ``secret``, ``password``, ``key`` ...), at
any depth of nested objects, are sealed with ``secret_box`` (purpose
``external-system-config``, from ``SECRET_KEY``) into the new column, and
``config`` keeps them as ``********``. A row without such keys is left as it
is. The downgrade unseals them back into ``config`` and drops the column; it
stops with an error, changing nothing, when ``SECRET_KEY`` changed since the
upgrade (the secrets cannot be read).

**credential_audit_logs.** ``system_name`` (varchar 255) is added and filled
from the row's system, then made NOT NULL. ``system_id`` becomes nullable and
its foreign key ``ON DELETE SET NULL`` (was ``CASCADE``), so deleting a system
keeps its credential history. The downgrade deletes the rows whose system is
gone (the old schema has no place for them, and its CASCADE would have
deleted them), restores ``CASCADE`` and NOT NULL, and drops ``system_name``.

**issued_credentials.** ``ix_issued_credentials_token_hash`` becomes UNIQUE.
"""

from __future__ import annotations

import json
import re
from typing import Any

import sqlalchemy as sa

from alembic import op
from specivo.core import secret_box

revision = "0160"
down_revision = "0159"
branch_labels = None
depends_on = None

_PURPOSE = "external-system-config"
_MASK = "********"
_SECRET_KEY = re.compile(r"token|secret|pass|pwd|credential|private|auth|key|cookie|signature", re.IGNORECASE)
_TOKEN_INDEX = "ix_issued_credentials_token_hash"  # noqa: S105 - an index name
_SYSTEM_FK = "credential_audit_logs_system_id_fkey"


def _split(config: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    masked: dict[str, Any] = {}
    secrets: dict[str, Any] = {}
    for name, value in config.items():
        if _SECRET_KEY.search(name):
            masked[name], secrets[name] = _MASK, value
        elif isinstance(value, dict):
            masked[name], inner = _split(value)
            if inner:
                secrets[name] = inner
        else:
            masked[name] = value
    return masked, secrets


def _merge(masked: dict[str, Any], secrets: dict[str, Any]) -> dict[str, Any]:
    merged = dict(masked)
    for name, value in secrets.items():
        current = merged.get(name)
        merged[name] = _merge(current, value) if isinstance(current, dict) and isinstance(value, dict) else value
    return merged


def _drop_system_fk() -> None:
    # The constraint kept PostgreSQL's default name since 0001; look it up rather than trust that.
    names = op.get_bind().execute(
        sa.text(
            "SELECT conname FROM pg_constraint WHERE conrelid = 'credential_audit_logs'::regclass"
            " AND contype = 'f' AND conkey = ARRAY[(SELECT attnum FROM pg_attribute"
            " WHERE attrelid = 'credential_audit_logs'::regclass AND attname = 'system_id')]::smallint[]"
        )
    )
    for (name,) in names:
        op.drop_constraint(name, "credential_audit_logs", type_="foreignkey")


def _seal_configs() -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, config FROM external_systems ORDER BY id")).all()
    for system_id, config in rows:
        masked, secrets = _split(config or {})
        if not secrets:
            continue
        sealed = secret_box.encrypt(json.dumps(secrets, separators=(",", ":")), _PURPOSE)
        bind.execute(
            sa.text(
                "UPDATE external_systems SET config = CAST(:c AS jsonb), config_secrets_encrypted = :s WHERE id = :i"
            ),
            {"c": json.dumps(masked), "s": sealed, "i": system_id},
        )


def _unseal_configs() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT id, config, config_secrets_encrypted FROM external_systems"
            " WHERE config_secrets_encrypted IS NOT NULL ORDER BY id"
        )
    ).all()
    # Decrypt every row before writing any, so a rotated SECRET_KEY stops the downgrade before it changes data.
    restored = [(i, _merge(c, json.loads(secret_box.decrypt(s, _PURPOSE)))) for i, c, s in rows]
    for system_id, config in restored:
        bind.execute(
            sa.text("UPDATE external_systems SET config = CAST(:c AS jsonb) WHERE id = :i"),
            {"c": json.dumps(config), "i": system_id},
        )


def upgrade() -> None:
    op.add_column("external_systems", sa.Column("config_secrets_encrypted", sa.Text(), nullable=True))
    _seal_configs()

    op.add_column("credential_audit_logs", sa.Column("system_name", sa.String(255), nullable=True))
    op.execute(
        "UPDATE credential_audit_logs l SET system_name = s.name FROM external_systems s WHERE s.id = l.system_id"
    )
    op.alter_column("credential_audit_logs", "system_name", nullable=False)
    _drop_system_fk()
    op.alter_column("credential_audit_logs", "system_id", nullable=True)
    op.create_foreign_key(
        _SYSTEM_FK, "credential_audit_logs", "external_systems", ["system_id"], ["id"], ondelete="SET NULL"
    )

    op.drop_index(_TOKEN_INDEX, table_name="issued_credentials")
    op.create_index(_TOKEN_INDEX, "issued_credentials", ["token_hash"], unique=True)


def downgrade() -> None:
    _unseal_configs()  # first: a rotated SECRET_KEY stops the downgrade before anything else changes
    op.drop_column("external_systems", "config_secrets_encrypted")

    op.drop_index(_TOKEN_INDEX, table_name="issued_credentials")
    op.create_index(_TOKEN_INDEX, "issued_credentials", ["token_hash"])

    op.execute("DELETE FROM credential_audit_logs WHERE system_id IS NULL")
    _drop_system_fk()
    op.alter_column("credential_audit_logs", "system_id", nullable=False)
    op.create_foreign_key(
        _SYSTEM_FK, "credential_audit_logs", "external_systems", ["system_id"], ["id"], ondelete="CASCADE"
    )
    op.drop_column("credential_audit_logs", "system_name")
