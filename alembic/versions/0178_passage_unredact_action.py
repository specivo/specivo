"""Transcript history: the ``unredact`` action (an administrator undid a redaction).

Create Date: 2026-12-22
Revision ID: 0178
Revises: 0177

Touches only schema ``conv``: adds ``unredact`` to
``ck_passage_revisions_action``
(``specivo.conversations.services.transcript_redaction``, "Undo"). No
existing row changes on upgrade; nothing needs to be run after it.

Downgrade: the older release has no undo. The downgrade deletes the
``unredact`` rows of the history, which the older constraint does not allow;
the text such a row kept (the words of an undone redaction that could not be
put back in the passage) goes with it. What an undo restored stays restored:
the passages and the history rows it gave back their text keep it, and the
undone redaction stays gone. Its ``redact`` row keeps ``details.undone`` and
the id of the gone redaction, which the older release ignores and offers to
purge: that purge answers 404 and changes nothing.

The values are written out here, not imported, so this revision stays as it
is when the application's lists change.
"""

from __future__ import annotations

from alembic import op

revision = "0178"
down_revision = "0177"
branch_labels = None
depends_on = None

_OLD_ACTIONS = ("edit_text", "change_speaker", "split", "merge", "delete", "import", "verify", "unverify", "redact")
_NEW_ACTIONS = (*_OLD_ACTIONS, "unredact")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def _actions(values: tuple[str, ...]) -> None:
    op.execute("ALTER TABLE conv.passage_revisions DROP CONSTRAINT ck_passage_revisions_action")
    op.execute(
        f"ALTER TABLE conv.passage_revisions ADD CONSTRAINT ck_passage_revisions_action CHECK ({_in('action', values)})"
    )


def upgrade() -> None:
    _actions(_NEW_ACTIONS)


def downgrade() -> None:
    op.execute("DELETE FROM conv.passage_revisions WHERE action = 'unredact'")
    _actions(_OLD_ACTIONS)
