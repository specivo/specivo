"""Codes a person sends to a bot in a chat: how they look and how they are stored.

Only the SHA-256 of a code is stored: 25 characters of a 32-letter alphabet
are 125 random bits, so a slow hash adds nothing.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta

CODE_LIFETIME = timedelta(minutes=30)
#: No I, L, O or U: nothing to misread when a code is typed.
_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_GROUPS, _GROUP = 5, 5


def new_code() -> str:
    return "-".join("".join(secrets.choice(_ALPHABET) for _n in range(_GROUP)) for _g in range(_GROUPS))


def hash_code(code: str) -> str:
    """The stored form of *code*, however it was typed (case, spaces, dashes)."""
    plain = "".join(c for c in code.upper() if c.isalnum())
    return hashlib.sha256(plain.encode()).hexdigest()
