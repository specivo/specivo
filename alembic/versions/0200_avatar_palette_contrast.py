"""Avatar palette: darker values for the three default colours below 4.5:1 with their initials.

Create Date: 2026-12-23
Revision ID: 0200
Revises: 0180

The palette row is rewritten in Python (it is one row): ``IS JSON`` would need
PostgreSQL 16, and PostgreSQL 15 is still supported.

The default avatar palette had three colours on which neither the dark nor the
white initials reached 4.5:1 (``readable_text_on``): ``#5B8C5A``, ``#B85C4A``
and ``#6B7B8D``. The application now ships ``#4F7D4E``, ``#B65947`` and
``#5F6F80`` (same hue, slightly darker, white initials at 4.5:1 or more).

Two places can hold the old values, and both are rewritten:

- the ``avatar_color_palette`` setting (a JSON list written by the seed or the
  admin settings API): each string entry that equals an old value, case
  ignored, becomes the new value; order and the other entries stay. A value
  that is not a JSON array, or holds no old value, is left alone (for one that
  is not a list the application falls back to the default palette);
- ``users.preferences ->> 'avatar_color'``: a user whose colour equals an old
  value, case ignored, gets the new value. Other preference keys stay.

Nothing needs to be run after it.

Downgrade: the same rewrite from the new values back to the old ones (written
in upper case, as the old palette had them). A new value that an administrator
or a user picked on purpose after the upgrade is turned back too: the two cannot
be told apart.

The values are written out here, not imported, so this revision stays as it
is when the application's palette changes.
"""

from __future__ import annotations

import json

import sqlalchemy as sa

from alembic import op

revision = "0200"
down_revision = "0180"
branch_labels = None
depends_on = None

# (old, new), upper case.
_REPLACEMENTS = (
    ("#5B8C5A", "#4F7D4E"),
    ("#B85C4A", "#B65947"),
    ("#6B7B8D", "#5F6F80"),
)

_SELECT_PALETTE = sa.text("SELECT value FROM settings WHERE key = 'avatar_color_palette'")
_UPDATE_PALETTE = sa.text("UPDATE settings SET value = :value WHERE key = 'avatar_color_palette'")

_USERS = sa.text(
    """
    UPDATE users SET preferences = jsonb_set(preferences, '{avatar_color}', to_jsonb(CAST(:new AS text)))
    WHERE jsonb_typeof(preferences) = 'object'
      AND jsonb_typeof(preferences -> 'avatar_color') = 'string'
      AND upper(preferences ->> 'avatar_color') = :old
    """
)


def _rewrite_palette(bind: sa.Connection, mapping: dict[str, str]) -> None:
    """Swap the mapped entries of the stored palette (one row, rewritten in Python to run on PostgreSQL 15)."""
    raw = bind.execute(_SELECT_PALETTE).scalar_one_or_none()
    try:
        palette = json.loads(raw) if raw is not None else None
    except TypeError, ValueError:
        return
    if not isinstance(palette, list):
        return
    swapped = [mapping.get(e.upper(), e) if isinstance(e, str) else e for e in palette]
    if swapped != palette:
        bind.execute(_UPDATE_PALETTE, {"value": json.dumps(swapped)})


def _rewrite(pairs: tuple[tuple[str, str], ...]) -> None:
    bind = op.get_bind()
    _rewrite_palette(bind, dict(pairs))
    for old, new in pairs:
        bind.execute(_USERS, {"old": old, "new": new})


def upgrade() -> None:
    _rewrite(_REPLACEMENTS)


def downgrade() -> None:
    _rewrite(tuple((new, old) for old, new in _REPLACEMENTS))
