"""An external system's settings and its secrets, kept apart.

The API takes them as two objects, so nothing has to guess which values are
secret, and what is unsure is refused rather than stored in clear:

- ``config``: settings that are not secret, stored and returned as they are.
  :func:`find_secret` checks it at any depth, lists included (and JSON held in
  a string), and the broker refuses it with 422 ``secret_in_config``, naming
  the path (a path segment that itself looks secret shows as ``<key>``) and
  never the value. A key is refused when its name says secret
  (:func:`is_secret_name`: NFKC and casefolded whole words or camelCase parts
  such as ``token``, ``apiKey``, ``client_secret``, ``dsn``, ``webhook``, or a
  run-together word that starts with ``secret``/``token``/``password`` or ends
  in ``key``), unless it is on the allow-list (``*_id`` identifiers other than
  ``secret_id``/``session_id``, ``project_key``,
  ``public_key``, ``include_private``). A string is refused when it looks
  like a secret (:func:`is_secret_value`): user info in a URL or in
  ``user:pass@host``, a secret-named parameter in a URL's query or fragment,
  a known webhook URL, ``Bearer``/``token`` followed by a long value,
  ``<secret name>=value`` or ``<secret name>: value``, a PEM block, or a
  well-known token prefix (``ghp_``, ``github_pat_``, ``glpat-``, ``xoxb-``,
  ``sk-``, ``AKIA…``).
- A credential's ``scope`` is checked by name and by value, except the
  entries of a ``permissions`` map whose value is a plain access level
  (:func:`scope_for_check`): GitHub App style maps name things like
  ``secrets`` or ``gpg_keys`` as what may be reached.
- ``secrets``: a flat object of name to string, write-only, at most
  :data:`MAX_SECRETS` names of :data:`MAX_SECRET_BYTES` each. It is sealed
  whole with ``secret_box`` (purpose :data:`CONFIG_SECRET_PURPOSE`) into
  ``external_systems.config_secrets_encrypted``; responses show only the names
  (``secret_names``). :func:`unseal_secrets` reads it back for the code that
  talks to the system.

Sealed shape: ``{"secrets": {name: value}, "origins": {name: origin}}``.
``origins`` is set only for secrets that migration 0160 moved out of an older
``config``: ``{"path": [key, ...], "json": bool}`` says where the value was
(``[]``: the whole config) and whether it was JSON other than a string, in
which case the value is that JSON, encoded. The downgrade puts each one back
there. Origins travel with their secret through :func:`seal_secrets` and
:func:`update_secrets`, and are dropped with it.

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
import unicodedata
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from specivo.core import secret_box

__all__ = [
    "CONFIG_SECRET_PURPOSE",
    "MAX_SECRETS",
    "MAX_SECRET_BYTES",
    "SECRET_MASK",
    "SealedSecrets",
    "find_secret",
    "is_secret_name",
    "is_secret_value",
    "seal_secrets",
    "secrets_problem",
    "unseal",
    "unseal_secrets",
    "update_secrets",
]

CONFIG_SECRET_PURPOSE = "external-system-config"  # noqa: S105 - a key derivation label, not a secret
SECRET_MASK = "********"  # noqa: S105 - the placeholder that stands for a stored secret
MAX_SECRETS = 50
MAX_SECRET_BYTES = 8 * 1024
# Bound work on each scalar passed to the secret patterns. Larger values
# must use the write-only secrets field or be broken into structured data.
_MAX_PUBLIC_VALUE_CHARS = 2048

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
#: Run-together words (``secretkey``, ``accesskey``, ``tokenvalue``) that start or end like a secret.
SECRET_PREFIXES = ("secret", "token", "password")
SECRET_SUFFIXES = ("token", "secret", "password", "passwd", "key")
#: Names that look secret by the words above but are not.
ALLOWED_NAMES = frozenset({"project_key", "public_key", "include_private"})
# ``*_id`` names are identifiers, except these, whose "id" is itself a secret
# (Vault AppRole ``secret_id``, a session cookie ``session_id``).
_SECRET_ID_STEMS = frozenset({"secret", "password", "passwd", "pwd", "pass", "credential", "credentials", "session"})

_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_URL = re.compile(r"[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_NAME_BEFORE_VALUE = r"(?:token|secret|password|passwd|pass|pwd|api[_-]?key|private[_-]?key|credentials?|authorization)"
_SECRET_VALUE = re.compile(
    "|".join(
        [
            r"\bbearer\s+\S{4,}",
            r"\btoken\s+\S{8,}",
            # ``Basic`` followed by base64 (it holds a digit, ``+``, ``/`` or ``=``), not by a word.
            r"\bbasic\s+(?=[A-Za-z0-9+/]*[0-9+/=])[A-Za-z0-9+/]{8,}={0,2}",
            rf"(?:^|[^A-Za-z0-9])(?:[A-Za-z0-9]+[_-])*{_NAME_BEFORE_VALUE}\s*[=:]\s*\S",
            r"-----BEGIN",
            r"(?:^|[\s,;(\"'])[^\s:/@\"']+:[^\s/@\"']+@[A-Za-z0-9][A-Za-z0-9.-]*",
            r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_\w{16,}|glpat-[\w-]{16,}|xox[abpr]-[\w-]{10,}"
            r"|sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16})",
        ]
    ),
    re.IGNORECASE,
)
_WEBHOOK_URL = re.compile(
    r"hooks\.slack\.com/|discord(app)?\.com/api/webhooks/|webhook\.office\.com/|outlook\.office\.com/webhook",
    re.IGNORECASE,
)
_SECRET_NAME_SHAPE = re.compile(r"^[A-Za-z0-9_.\-\[\]#]{1,200}$")


def _words(name: str) -> list[str]:
    normal = unicodedata.normalize("NFKC", name)
    return [w.casefold() for w in _WORD.findall(normal)]


def is_secret_name(name: str) -> bool:
    """Whether a key or parameter called *name* holds a secret."""
    folded = unicodedata.normalize("NFKC", name).casefold()
    if folded in ALLOWED_NAMES:
        return False
    words = _words(name)
    if len(words) > 1 and words[-1] == "id":
        # An identifier such as ``client_id`` or ``keyId``, but not ``secret_id`` or ``sessionId``.
        return bool(set(words[:-1]) & _SECRET_ID_STEMS)
    return any(w in SECRET_WORDS or w.startswith(SECRET_PREFIXES) or w.endswith(SECRET_SUFFIXES) for w in words)


def _url_has_secret(value: str) -> bool:
    if _WEBHOOK_URL.search(value):
        return True
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return True  # an unparsable URL is not taken on trust
    if "@" in parts.netloc:
        return True
    params = [*parse_qsl(parts.query, keep_blank_values=True), *parse_qsl(parts.fragment, keep_blank_values=True)]
    return any(is_secret_name(name) for name, _ in params)


def is_secret_value(value: str) -> bool:
    """Whether the string *value* looks like a secret, whatever its key."""
    if len(value) > _MAX_PUBLIC_VALUE_CHARS or _SECRET_VALUE.search(value):
        return True
    return bool(_URL.match(value.strip())) and _url_has_secret(value)


def _as_json(value: str) -> Any:
    """The JSON object or list a string holds, or None."""
    if not value.lstrip().startswith(("{", "[")):
        return None
    try:
        parsed = json.loads(value)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict | list) else None


def _segment(name: Any) -> str:
    text = str(name)
    return "<key>" if is_secret_value(text) else text


def _children(value: Any, path: str, names: bool) -> list[tuple[str, Any, bool]]:
    """(path, child, whether its key is a secret) for each child of an object or a list."""
    if isinstance(value, dict):
        out = []
        for name, item in value.items():
            here = f"{path}.{_segment(name)}" if path else _segment(name)
            # A key that itself looks like a secret value is one, whatever *names* says.
            secret = is_secret_value(str(name)) or (names and is_secret_name(str(name)))
            out.append((here, item, secret))
        return out
    if isinstance(value, list):
        return [(f"{path}[{index}]", item, False) for index, item in enumerate(value)]
    return []


def _string_secret(value: str, path: str, names: bool) -> str | None:
    parsed = _as_json(value)
    if parsed is not None:
        return path if find_secret(parsed, path, names=names) is not None else None
    return path if is_secret_value(value) else None


PERMISSION_LEVELS = frozenset({"read", "write", "admin", "none"})


def scope_for_check(scope: Any) -> Any:
    """*scope* without the entries of a ``permissions`` map whose value is a plain access level.

    A permission map (GitHub App style) names what a credential reaches with
    keys such as ``secrets`` or ``gpg_keys``; those entries are not secrets.
    Every other key of a scope is still checked by name as well as by value.
    """
    if not isinstance(scope, dict) or not isinstance(scope.get("permissions"), dict):
        return scope
    kept = {
        k: v for k, v in scope["permissions"].items() if not (isinstance(v, str) and v.casefold() in PERMISSION_LEVELS)
    }
    return {**scope, "permissions": kept}


def find_secret(value: Any, path: str = "", *, names: bool = True) -> str | None:
    """The path of the first secret in *value*, at any depth; None when there is none.

    *names*: also refuse keys whose name says secret (False checks values only).
    """
    if isinstance(value, str):
        return _string_secret(value, path, names)
    for here, item, secret_name in _children(value, path, names):
        found = here if secret_name else find_secret(item, here, names=names)
        if found is not None:
            return found
    return None


def secrets_problem(secrets: dict[str, Any], config: dict[str, Any]) -> str | None:
    """Why *secrets* cannot be stored (the message never shows a value); None when they can."""
    if len(secrets) > MAX_SECRETS:
        return f"secrets: at most {MAX_SECRETS} names"
    for name, value in secrets.items():
        if not _SECRET_NAME_SHAPE.match(name):
            return f"secrets: the name {name[:60]!r} must be 1-200 letters, digits or '_.-[]#'"
        if name in config:
            return f"secrets.{name}: the name is also a config key"
        if not isinstance(value, str) or not value:
            return f"secrets.{name}: the value must be a non-empty string"
        if len(value.encode("utf-8")) > MAX_SECRET_BYTES:
            return f"secrets.{name}: the value is longer than {MAX_SECRET_BYTES} bytes"
        if value == SECRET_MASK:
            return f"secrets.{name}: {SECRET_MASK!r} stands for a stored value and cannot be one"
    return None


@dataclass(frozen=True)
class SealedSecrets:
    """Secrets by name, and where migration 0160 found those it moved (see the module docstring)."""

    secrets: dict[str, str] = field(default_factory=dict)
    origins: dict[str, dict[str, Any]] = field(default_factory=dict)


def seal_secrets(secrets: dict[str, str], origins: dict[str, dict[str, Any]] | None = None) -> str | None:
    """A ``secret_box`` token of *secrets* with the *origins* of those names, or None when there are none."""
    if not secrets:
        return None
    kept = {name: origin for name, origin in (origins or {}).items() if name in secrets}
    blob = {"secrets": secrets, "origins": kept}
    return secret_box.encrypt(json.dumps(blob, separators=(",", ":")), CONFIG_SECRET_PURPOSE)


def unseal(sealed: str | None) -> SealedSecrets:
    """The secrets and origins sealed in *sealed* (empty for None).

    Raises :class:`specivo.core.secret_box.SecretUnreadableError` when the
    token cannot be read with the current ``SECRET_KEY``.
    """
    if sealed is None:
        return SealedSecrets()
    blob = json.loads(secret_box.decrypt(sealed, CONFIG_SECRET_PURPOSE))
    return SealedSecrets(dict(blob["secrets"]), dict(blob.get("origins", {})))


def unseal_secrets(sealed: str | None) -> dict[str, str]:
    """The secrets sealed in *sealed* by name (see :func:`unseal`)."""
    return unseal(sealed).secrets


def update_secrets(stored: SealedSecrets, sent: dict[str, str]) -> SealedSecrets:
    """The secrets after an update: the mask keeps a stored value, a name not sent goes, a value replaces.

    A kept or replaced secret keeps its origin. Raises ``KeyError`` for the
    mask sent under a name that is not stored.
    """
    updated: dict[str, str] = {}
    for name, value in sent.items():
        if value == SECRET_MASK:
            if name not in stored.secrets:
                raise KeyError(name)
            updated[name] = stored.secrets[name]
        else:
            updated[name] = value
    origins = {name: origin for name, origin in stored.origins.items() if name in updated}
    return SealedSecrets(updated, origins)
