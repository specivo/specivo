"""The configuration of an external system, with its secret values sealed apart.

An external system's ``config`` is free-form JSON: the broker has no schema per
``system_type`` (the type is any string an administrator registers). So the
secret values are found by **name**, not by a list per type: a key whose name
contains one of the words in :data:`SECRET_KEY_PATTERN` (``token``,
``secret``, ``password``, ``key``, ``auth`` ...) holds a secret, at any depth
of nested objects. A per-type list fails open (a new type, or a field nobody
listed, is stored and returned in clear); the naming rule fails closed (a
harmless field with such a name is only masked as well).

Stored form:

- ``external_systems.config`` keeps the configuration with every secret value
  replaced by :data:`SECRET_MASK`. It is what every response returns, so no
  endpoint can return a secret, and listing systems needs no decryption.
- ``external_systems.config_secrets_encrypted`` is a ``secret_box`` token
  (purpose :data:`CONFIG_SECRET_PURPOSE`) of the JSON of the secret values, in
  the same nesting, or NULL when there are none.

:func:`unseal_config` puts the two back together for code that has to use the
secrets. A value under a secret key is sealed whole (an object too); lists are
not searched.
"""

from __future__ import annotations

import json
import re
from typing import Any

from specivo.core import secret_box

__all__ = [
    "CONFIG_SECRET_PURPOSE",
    "SECRET_KEY_PATTERN",
    "SECRET_MASK",
    "is_secret_key",
    "seal_config",
    "unseal_config",
]

CONFIG_SECRET_PURPOSE = "external-system-config"  # noqa: S105 - a key derivation label, not a secret
SECRET_MASK = "********"  # noqa: S105 - the placeholder shown instead of a secret
#: Words that mark a configuration key as secret, matched anywhere in the name, case ignored.
SECRET_KEY_PATTERN = re.compile(r"token|secret|pass|pwd|credential|private|auth|key|cookie|signature", re.IGNORECASE)


def is_secret_key(name: str) -> bool:
    """Whether the configuration key *name* holds a secret value."""
    return SECRET_KEY_PATTERN.search(name) is not None


def _split(config: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (config with secret values masked, the secret values in the same nesting)."""
    masked: dict[str, Any] = {}
    secrets: dict[str, Any] = {}
    for name, value in config.items():
        if is_secret_key(name):
            masked[name] = SECRET_MASK
            secrets[name] = value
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


def seal_config(config: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """Split *config* into its masked form and a sealed token of its secrets (None when it has none)."""
    masked, secrets = _split(config)
    if not secrets:
        return masked, None
    return masked, secret_box.encrypt(json.dumps(secrets, separators=(",", ":")), CONFIG_SECRET_PURPOSE)


def unseal_config(masked: dict[str, Any], sealed: str | None) -> dict[str, Any]:
    """The full configuration: *masked* with the secrets of *sealed* put back.

    Raises :class:`specivo.core.secret_box.SecretUnreadableError` when the
    token cannot be read with the current ``SECRET_KEY``.
    """
    if sealed is None:
        return dict(masked)
    return _merge(masked, json.loads(secret_box.decrypt(sealed, CONFIG_SECRET_PURPOSE)))
