"""Imports of a chat's older history from an export file.

``history_imports``
    One row per import: who asked for it and through what, how far it is
    (``position``: entries of the file dealt with), what became of the
    messages (``counts``), and why it ended early (``error``, a code). At most
    one import of a chat is open at a time. It keeps no text and no names.
``history_import_files``
    The file, only while its import is open. It holds other people's messages,
    so it is a row that goes in the transaction that ends the import, however
    it ends, and with its conversation (``ON DELETE CASCADE``).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.conversations.models.conversation import SCHEMA, in_list
from specivo.models.base import Base

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
#: Somebody's data was erased while it was open: the file may have held it.
CANCELLED = "cancelled"
IMPORT_STATES: tuple[str, ...] = (QUEUED, RUNNING, DONE, FAILED, CANCELLED)
OPEN_STATES: tuple[str, ...] = (QUEUED, RUNNING)
_SOFT_REFERENCES = ("user_id", "api_key_id", "agent_session_id", "on_behalf_of_id")


class HistoryImport(Base):
    """One import; see the module docstring."""

    __tablename__ = "history_imports"
    __table_args__ = (
        CheckConstraint(in_list("state", IMPORT_STATES), name="ck_history_imports_state"),
        Index("ix_history_imports_conversation_id", "conversation_id"),
        Index(
            "uq_history_imports_open",
            "conversation_id",
            unique=True,
            postgresql_where=text(in_list("state", OPEN_STATES)),
        ),
        # Soft references (no foreign key): a core delete clears them by these (soft_references).
        *(
            Index(f"ix_history_imports_{name}", name, postgresql_where=text(f"{name} IS NOT NULL"))
            for name in _SOFT_REFERENCES
        ),
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.conversations.id", ondelete="CASCADE"), nullable=False
    )
    state: Mapped[str] = mapped_column(String(10), nullable=False, default=QUEUED, server_default=text(f"'{QUEUED}'"))
    #: Entries of the file, and how many of them are dealt with.
    entries: Mapped[int] = mapped_column(Integer, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    #: Messages by what became of them.
    counts: Mapped[dict[str, int]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    #: The times of the oldest and the newest message of the file.
    first_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Failed tries in a row; the job gives up after a few.
    attempts: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0, server_default=text("0"))
    error: Mapped[str | None] = mapped_column(String(100), nullable=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Whether it was asked for with an API key: once the key is gone, nobody goes on with it.
    through_key: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    api_key_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    agent_session_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    on_behalf_of_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    autonomous: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class HistoryImportFile(Base):
    """The file of an open import; see the module docstring."""

    __tablename__ = "history_import_files"
    __table_args__ = ({"schema": SCHEMA},)

    import_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.history_imports.id", ondelete="CASCADE"), primary_key=True
    )
    content: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
