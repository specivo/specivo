"""E-mail addresses compared as mailboxes, without Unicode case folding.

``str.lower``, ``str.casefold``, NFC/NFKC and the database's ``lower()`` under a
Unicode collation map look-alikes onto ASCII: U+212A KELVIN SIGN becomes ``k``,
U+017F LONG S ``s``, and glibc maps U+0130 to ``i``. Two different mailboxes then
"match", which is an account takeover wherever an address selects an account.
Here local parts compare lower-cased only when ASCII and exactly otherwise, and
domains compare as lower-case IDNA A-labels.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import ColumnElement, String, func, literal

try:  # IDNA 2008 with UTS #46 (installed with httpx); without it a Unicode domain is none.
    import idna as _idna
except ImportError:  # pragma: no cover - the package ships with the web stack
    _idna = None  # type: ignore[assignment]

#: The longest domain and label (RFC 1035).
DOMAIN_MAX = 253
LABEL_MAX = 63
#: The longest stored address (the width of ``users.email``).
STORED_MAX = 255
_DOMAIN = re.compile(r"^[a-z0-9_](?:[a-z0-9_\-]*[a-z0-9_])?(?:\.[a-z0-9_](?:[a-z0-9_\-]*[a-z0-9_])?)*$")
_ASCII_UPPER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def ascii_lower(value: str) -> str:
    """*value* with only its ASCII letters lower-cased: what ``lower(x COLLATE "C")`` gives in PostgreSQL."""
    return value.translate(_ASCII_UPPER)


def ascii_lower_or_none(value: str) -> str | None:
    """*value* lower-cased, or None when it is not ASCII (``str.lower`` folds lookalikes such as U+212A to ASCII)."""
    return value.lower() if value.isascii() else None


def _domain_part(value: str) -> str | None:
    """The part after the last ``@`` outside a quoted local part; None on unbalanced or stray quotes."""
    at = -1
    quoted = escaped = False
    for index, char in enumerate(value):
        if escaped:
            escaped = False
        elif char == "\\" and quoted:
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == "@" and not quoted:
            at = index
    if quoted:
        return None
    domain = value[at + 1 :]
    return None if '"' in domain else domain


def normalize_domain(value: str | None, *, idn: bool = False) -> str | None:
    """*value* as a lower-case ASCII domain (the part after ``@`` of an address); None when it is not one.

    A quoted local part may hold ``@`` and spaces; only the domain after it
    counts. With *idn*, a Unicode domain (from a ``From`` header) is turned into
    its A-labels; without it (values in ``Authentication-Results``, which
    servers write in A-labels) a non-ASCII domain is none.
    """
    if not value:
        return None
    text = value.strip()
    if text.startswith("<") and text.endswith(">"):
        text = text[1:-1]
    part = _domain_part(text)
    if part is None:
        return None
    domain = part.strip().rstrip(".")
    if not domain.isascii():
        converted = _a_labels(domain) if idn else None
        if converted is None:
            return None
        domain = converted
    domain = domain.lower()
    if not domain or len(domain) > DOMAIN_MAX or not _DOMAIN.match(domain):
        return None
    if any(len(label) > LABEL_MAX for label in domain.split(".")):
        return None
    return domain


def _split_address(value: str) -> tuple[str, str] | None:
    """*value* as ``(local part, domain in lower-case A-labels)``; None when it is no address."""
    text = value.strip()
    if text.startswith("<") and text.endswith(">"):
        text = text[1:-1]
    part = _domain_part(text)
    domain = normalize_domain(text, idn=True)
    if part is None or domain is None or len(part) >= len(text):
        return None
    local = text[: len(text) - len(part) - 1]
    return (local, domain) if local else None


def stored_email(value: str) -> str | None:
    """*value* as an account stores it: the local part exactly as given, the domain in lower-case A-labels.

    One mailbox then has one stored form, whether it came with a Unicode domain
    (``user@bücher.example``) or its IDNA form (``user@xn--bcher-kva.example``),
    so the unique index on ``lower(email)`` and :func:`email_matches` see the
    two as one address. None when *value* is no address or its domain cannot be
    IDNA-encoded (or its A-labels make it longer than :data:`STORED_MAX`): the
    caller refuses it as an invalid address. Never lower-cases or
    NFC-normalizes the local part (NFC maps U+212A to ``K``).
    """
    parts = _split_address(value)
    if parts is None:
        return None
    stored = f"{parts[0]}@{parts[1]}"
    return stored if len(stored) <= STORED_MAX else None


def email_lookup_key(value: str) -> str:
    """The lower-cased stored form of *value*, to compare with ``lower(email)``; *value* lower-cased if it is none."""
    return (stored_email(value) or value.strip()).lower()


def same_address(left: str | None, right: str | None) -> bool:
    """Whether *left* and *right* name the same mailbox, compared without Unicode case folding.

    ``str.casefold`` maps look-alikes onto ASCII (U+017F to ``s``, U+212A to
    ``k``, ``ß`` to ``ss``), so a different mailbox would "match". Domains
    compare as lower-case A-labels. Local parts compare lower-cased when both
    are ASCII, exactly otherwise. No alias folding: ``a+tag`` is another address.
    Never NFC-normalize the local parts: NFC maps U+212A to ``K`` too.
    """
    sides = [_split_address(value) if value else None for value in (left, right)]
    if sides[0] is None or sides[1] is None:
        return False
    (left_local, left_domain), (right_local, right_domain) = sides[0], sides[1]
    if left_domain != right_domain:
        return False
    left_ascii, right_ascii = ascii_lower_or_none(left_local), ascii_lower_or_none(right_local)
    if left_ascii is not None and right_ascii is not None:
        return left_ascii == right_ascii
    return left_local == right_local


def _a_labels(domain: str) -> str | None:
    """*domain* in A-labels by IDNA 2008 (non-transitional UTS #46: ``ß`` stays apart from ``ss``); None if invalid."""
    if _idna is None or len(domain) > 4 * DOMAIN_MAX:
        return None
    try:
        return _idna.encode(domain, uts46=True, transitional=False).decode("ascii")
    except _idna.IDNAError, UnicodeError, ValueError:
        return None


def same_stored_address(left: str, right: str) -> bool:
    """Whether two addresses as written are the same, ASCII letters compared case-insensitively.

    The rule for deciding which account an address picks and whether a new
    address is only a change of case: the same as :func:`email_matches` in SQL.
    Stricter than :func:`same_address`, which also maps a domain through UTS #46
    (full-width letters, U+212A, U-labels) and drops trailing dots.
    """
    return ascii_lower(left) == ascii_lower(right)


def email_matches(column: Any, address: str) -> ColumnElement[bool]:
    """SQL: *column* holds *address*, ASCII letters compared case-insensitively and everything else exactly.

    ``lower()`` under the database's (Unicode) collation folds U+212A to ``k``
    and U+0130 to ``i``; under ``"C"`` it changes ASCII letters only. Give
    *address* in its :func:`stored_email` form, the form every write stores:
    another IDNA form of its domain is not found.
    """
    return func.lower(column.collate("C")) == ascii_lower(address)


def email_taken_by(column: Any, address: str) -> ColumnElement[bool]:
    """SQL: *column* holds *address* or a look-alike of it, by the expression of the unique address index.

    For "is this address taken" only, never to pick an account. Both sides go
    through the database's ``lower()``: Python's ``str.lower`` disagrees with it
    (U+0130, final sigma), and a check that misses what the index catches ends
    in an IntegrityError instead of a clear refusal. Give *address* in its
    :func:`stored_email` form, as for :func:`email_matches`.
    """
    return func.lower(column) == func.lower(literal(address, String))


__all__ = [
    "DOMAIN_MAX",
    "LABEL_MAX",
    "STORED_MAX",
    "ascii_lower",
    "ascii_lower_or_none",
    "email_lookup_key",
    "email_matches",
    "email_taken_by",
    "normalize_domain",
    "same_address",
    "same_stored_address",
    "stored_email",
]
