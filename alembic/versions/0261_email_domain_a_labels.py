"""Store every account email with its domain in lower-case IDNA A-labels.

Create Date: 2026-12-26
Revision ID: 0261
Revises: 0231

One mailbox can be written with a Unicode domain (``user@bücher.example``) or
its A-labels (``user@xn--bcher-kva.example``). From this release every write
stores the A-label form, so the unique index ``uq_users_email_ci`` and the
account lookups see one form only. This migration rewrites the addresses
stored before: the domain becomes lower-case A-labels, the local part stays
exactly as it is.

Two accounts that hold the same mailbox in both forms are not merged: the row
whose rewrite would collide with another under ``uq_users_email_ci`` is left
unchanged, and each such pair is logged as a warning with the two user ids
(never the addresses), for an administrator to resolve. Until then SSO auto-link and SCIM adoption
find both accounts and pick neither, and the unchanged account signs in with
its login only (sign-in by email finds the other one). A domain not written as
IDNA labels (one that cannot be encoded, a trailing dot, or characters UTS #46
would map, such as full-width letters) is left as it is and logged by id.

The rows are read in batches of :data:`_BATCH` by id. The downgrade does
nothing: the A-label form names the same mailbox.
"""

from __future__ import annotations

import logging
import re

import sqlalchemy as sa

from alembic import op

revision = "0261"
down_revision = "0231"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

_BATCH = 1000
#: The width of ``users.email``.
_STORED_MAX = 255
_DOMAIN_MAX = 253
_LABEL_MAX = 63
# The domain rule of specivo.core.email_address at the time of this migration.
_DOMAIN = re.compile(r"^[a-z0-9_](?:[a-z0-9_\-]*[a-z0-9_])?(?:\.[a-z0-9_](?:[a-z0-9_\-]*[a-z0-9_])?)*$")

_ASCII_UPPER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

_READ = sa.text("SELECT id, email FROM users WHERE id > :after ORDER BY id LIMIT :limit")
_HOLDER = sa.text("SELECT id FROM users WHERE lower(email) = lower(:email) AND id <> :id ORDER BY id LIMIT 1")
_WRITE = sa.text("UPDATE users SET email = :email WHERE id = :id")


def _a_labels(domain: str) -> str | None:
    """*domain* in A-labels when it is written exactly as IDNA 2008 labels (ASCII case aside); else None.

    As the application encodes it: non-transitional UTS #46, but nothing that
    mapping would change beyond ASCII case (full-width letters, U+212A, soft
    hyphens, zero-width characters) is accepted.
    """
    import idna

    if len(domain) > 4 * _DOMAIN_MAX:
        return None
    try:
        encoded = idna.encode(domain, uts46=True, transitional=False).decode("ascii")
        decoded = idna.decode(encoded)
    except idna.IDNAError, UnicodeError, ValueError:
        return None
    return encoded if decoded == domain.translate(_ASCII_UPPER) else None


def _stored_form(email: str) -> str | None:
    """*email* with its domain in lower-case A-labels; None when it is not written as IDNA labels.

    The domain is what follows the last ``@`` (a domain never holds one, a
    quoted local part may).
    """
    local, at, domain = email.rpartition("@")
    if not at or not local or domain.endswith("."):
        return None
    if not domain.isascii():
        encoded = _a_labels(domain)
        if encoded is None:
            return None
        domain = encoded
    domain = domain.lower()
    if not domain or len(domain) > _DOMAIN_MAX or not _DOMAIN.match(domain):
        return None
    if any(len(label) > _LABEL_MAX for label in domain.split(".")):
        return None
    stored = f"{local}@{domain}"
    return stored if len(stored) <= _STORED_MAX else None


def _rewrite(bind: sa.Connection, user_id: int, email: str) -> str:
    """Rewrite one row when its stored form differs; returns what happened (rewritten, kept, collision, invalid)."""
    stored = _stored_form(email)
    if stored is None:
        if not email.isascii() or email.endswith("."):
            logger.warning("users.email: user %s has a domain not written as IDNA labels; left unchanged", user_id)
            return "invalid"
        return "kept"
    if stored == email:
        return "kept"
    holder = bind.execute(_HOLDER, {"email": stored, "id": user_id}).scalar()
    if holder is not None:
        logger.warning(
            "users.email: user %s and user %s hold the same mailbox (two spellings of one domain); "
            "user %s left unchanged, resolve the pair by hand",
            user_id,
            holder,
            user_id,
        )
        return "collision"
    bind.execute(_WRITE, {"email": stored, "id": user_id})
    return "rewritten"


def upgrade() -> None:
    bind = op.get_bind()
    counts = {"rewritten": 0, "kept": 0, "collision": 0, "invalid": 0}
    after = 0
    while True:
        rows = bind.execute(_READ, {"after": after, "limit": _BATCH}).all()
        if not rows:
            break
        for user_id, email in rows:
            counts[_rewrite(bind, user_id, email)] += 1
        after = rows[-1][0]
    logger.info(
        "users.email: %s rewritten to lower-case A-label domains, %s left unchanged on a collision, "
        "%s left unchanged with an invalid domain",
        counts["rewritten"],
        counts["collision"],
        counts["invalid"],
    )
    if counts["collision"]:
        logger.warning(
            "users.email: %s account(s) share a mailbox with another account; see the warnings above",
            counts["collision"],
        )


def downgrade() -> None:
    """Nothing to undo: the A-label form names the same mailbox."""
