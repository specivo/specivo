"""An external system's settings and its secrets, kept apart.

The API takes them as two objects, so nothing has to guess which values are
secret, and what is unsure is refused rather than stored in clear:

- ``config``: settings that are not secret, stored and returned as they are.
  :func:`find_secret` checks it at any depth, lists included, and the broker
  refuses it with 422 ``secret_in_config`` (naming the path, never the value)
  when a key's name says secret (:func:`is_secret_name`: whole words or
  camelCase parts such as ``token``, ``apiKey``, ``client_secret``, ``dsn``,
  ``webhook``) or a string looks like one: a URL with user info (``u:p@``), a
  URL query parameter with such a name, a known webhook URL, a ``Bearer `` or
  ``Basic `` value, a PEM block (``-----BEGIN``), or ``password=`` /
  ``pwd=`` in a connection string. The same check refuses secrets in a
  credential's ``scope``.
- ``secrets``: a flat object of name to string, write-only. It is sealed whole
  with ``secret_box`` (purpose :data:`CONFIG_SECRET_PURPOSE`) into
  ``external_systems.config_secrets_encrypted``; responses show only the names
  (``secret_names``). :func:`unseal_secrets` reads it back for the code that
  talks to the system.

A sealed blob is not bound to its row: someone who can write the database can
copy one system's blob to another. That needs write access to the database,
which already gives everything else away.

Updating secrets (for a future PATCH): :func:`update_secrets` takes the stored
secrets and the ones sent. A name sent with :data:`SECRET_MASK` keeps its
stored value, a stored name that is not sent is removed, and any other value
replaces it. The mask is never a value: registering it is refused.
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from specivo.core import secret_box

__all__ = [
    "CONFIG_SECRET_PURPOSE",
    "SECRET_MASK",
    "find_secret",
    "is_secret_name",
    "seal_secrets",
    "unseal_secrets",
    "update_secrets",
]

CONFIG_SECRET_PURPOSE = "external-system-config"  # noqa: S105 - a key derivation label, not a secret
SECRET_MASK = "********"  # noqa: S105 - the placeholder that stands for a stored secret

#: Words that make a name secret when they are a whole word or camelCase part of it.
SECRET_WORDS = frozenset(
    {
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
    }
)
#: Endings that make a run-together lowercase word secret (``accesstoken``, ``clientsecret``).
SECRET_SUFFIXES = ("token", "secret", "password", "passwd", "apikey", "privatekey")
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_URL = re.compile(r"[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_SECRET_VALUE = re.compile(r"^\s*(bearer|basic)\s|-----BEGIN|\b(password|pwd)\s*=", re.IGNORECASE)
_WEBHOOK_URL = re.compile(
    r"hooks\.slack\.com/|discord(app)?\.com/api/webhooks/|webhook\.office\.com/|outlook\.office\.com/webhook",
    re.IGNORECASE,
)
_SECRET_NAME_SHAPE = re.compile(r"^[A-Za-z0-9_.\-\[\]#]{1,200}$")


def is_secret_name(name: str) -> bool:
    """Whether a key or parameter called *name* holds a secret."""
    words = [w.lower() for w in _WORD.findall(name)]
    return any(w in SECRET_WORDS or w.endswith(SECRET_SUFFIXES) for w in words)


def _url_has_secret(value: str) -> bool:
    if _WEBHOOK_URL.search(value):
        return True
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return True  # an unparsable URL is not taken on trust
    if "@" in parts.netloc:
        return True
    return any(is_secret_name(name) for name, _ in parse_qsl(parts.query, keep_blank_values=True))


def is_secret_value(value: str) -> bool:
    """Whether the string *value* looks like a secret, whatever its key."""
    if _SECRET_VALUE.search(value):
        return True
    return bool(_URL.match(value.strip())) and _url_has_secret(value)


def _children(value: Any, path: str) -> list[tuple[str, Any, bool]]:
    """(path, child, whether its key's name says secret) for each child of an object or a list."""
    if isinstance(value, dict):
        out = []
        for name, item in value.items():
            here = f"{path}.{name}" if path else str(name)
            out.append((here, item, is_secret_name(str(name))))
        return out
    if isinstance(value, list):
        return [(f"{path}[{index}]", item, False) for index, item in enumerate(value)]
    return []


def find_secret(value: Any, path: str = "") -> str | None:
    """The path of the first secret-looking key or string in *value*, at any depth; None when there is none."""
    if isinstance(value, str):
        return path if is_secret_value(value) else None
    for here, item, secret_name in _children(value, path):
        found = here if secret_name else find_secret(item, here)
        if found is not None:
            return found
    return None


def secrets_problem(secrets: dict[str, Any], config: dict[str, Any]) -> str | None:
    """Why *secrets* cannot be stored (the message never shows a value); None when they can."""
    for name, value in secrets.items():
        if not _SECRET_NAME_SHAPE.match(name):
            return f"secrets: the name {name[:60]!r} must be 1-200 letters, digits or '_.-[]#'"
        if name in config:
            return f"secrets.{name}: the name is also a config key"
        if not isinstance(value, str) or not value:
            return f"secrets.{name}: the value must be a non-empty string"
        if value == SECRET_MASK:
            return f"secrets.{name}: {SECRET_MASK!r} stands for a stored value and cannot be one"
    return None


def seal_secrets(secrets: dict[str, str]) -> str | None:
    """A ``secret_box`` token of *secrets*, or None when there are none."""
    if not secrets:
        return None
    return secret_box.encrypt(json.dumps({"secrets": secrets}, separators=(",", ":")), CONFIG_SECRET_PURPOSE)


def unseal_secrets(sealed: str | None) -> dict[str, str]:
    """The secrets sealed in *sealed* (empty for None).

    Raises :class:`specivo.core.secret_box.SecretUnreadableError` when the
    token cannot be read with the current ``SECRET_KEY``.
    """
    if sealed is None:
        return {}
    return dict(json.loads(secret_box.decrypt(sealed, CONFIG_SECRET_PURPOSE))["secrets"])


def update_secrets(stored: dict[str, str], sent: dict[str, str]) -> dict[str, str]:
    """The secrets after an update: the mask keeps a stored value, a name not sent goes, a value replaces.

    Raises ``KeyError`` for the mask sent under a name that is not stored.
    """
    updated: dict[str, str] = {}
    for name, value in sent.items():
        if value == SECRET_MASK:
            if name not in stored:
                raise KeyError(name)
            updated[name] = stored[name]
        else:
            updated[name] = value
    return updated
