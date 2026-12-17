"""Provenance columns of a stored link: who or what made it, for whom, and who confirmed it.

Every table that stores an edge of the link graph (``entity_links``,
``issue_relations``, ``concept_mentions``) mixes in :class:`ProvenanceMixin`
and adds :func:`provenance_table_args` to its ``__table_args__``, so the
columns, the check on ``origin`` and the indexes of the user, key and session
foreign keys are the same everywhere::

    class Edge(Base, ProvenanceMixin):
        __tablename__ = "edges"
        __table_args__ = (*provenance_table_args("edges"),)

Values are written by :func:`specivo.services.provenance.stamp` (never by
hand), which reads the acting principal of the request or task
(:mod:`specivo.services.acting_principal`). The derived read shape
(``confirmation``, on behalf of / autonomous / unknown) is
:func:`specivo.services.provenance.describe`.

Origins
-------
``person`` and ``agent`` are links made on purpose (a signed-in person; an
API key or MCP), ``text`` is parsed from what someone wrote, ``rule`` comes
from a deterministic rule, ``similarity`` from an accepted suggestion, ``llm``
from a model's reading, ``import`` from an import bundle, and ``unknown`` marks
rows older than provenance that could not be attributed, and writes made with
no principal and nobody signed in (``stamp`` never assumes a person). A row
inserted without a stamp gets ``unknown``: it is the only honest default.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

ORIGIN_PERSON = "person"
ORIGIN_AGENT = "agent"
ORIGIN_TEXT = "text"
ORIGIN_RULE = "rule"
ORIGIN_SIMILARITY = "similarity"
ORIGIN_LLM = "llm"
ORIGIN_IMPORT = "import"
ORIGIN_UNKNOWN = "unknown"
ORIGINS: tuple[str, ...] = (
    ORIGIN_PERSON,
    ORIGIN_AGENT,
    ORIGIN_TEXT,
    ORIGIN_RULE,
    ORIGIN_SIMILARITY,
    ORIGIN_LLM,
    ORIGIN_IMPORT,
    ORIGIN_UNKNOWN,
)

#: The SQL of the check on ``origin``, shared by the models and the migration.
ORIGIN_CHECK_SQL = "origin IN (" + ", ".join(f"'{origin}'" for origin in ORIGINS) + ")"

#: Foreign key columns of the mixin, each with a partial index (most rows hold none).
PROVENANCE_FK_COLUMNS: tuple[str, ...] = (
    "created_by_id",
    "created_via_api_key_id",
    "created_agent_session_id",
    "created_on_behalf_of_id",
    "confirmed_by_id",
    "confirmed_via_api_key_id",
    "confirmed_on_behalf_of_id",
)


class ProvenanceMixin:
    """Origin, creator, the person acted for, and confirmation of one stored link."""

    origin: Mapped[str] = mapped_column(
        String(12), nullable=False, default=ORIGIN_UNKNOWN, server_default=text(f"'{ORIGIN_UNKNOWN}'")
    )
    # Rule name, model name or importer; free text, never shown without escaping.
    origin_detail: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # NULL for ``text`` (the author of the text is read live) and for rows nobody made by hand.
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_via_api_key_id: Mapped[int | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )
    created_agent_session_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_sessions.id", ondelete="SET NULL"), nullable=True
    )
    # The person an agent or a model run acted for: a snapshot taken at write time.
    created_on_behalf_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # A run nobody started (a sweep, a service account that works for nobody).
    created_autonomous: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    confirmed_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    confirmed_via_api_key_id: Mapped[int | None] = mapped_column(
        ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )
    confirmed_on_behalf_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Confirmed before provenance was recorded: who is known, not whether in a browser or through a key.
    confirmed_channel_unknown: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )


#: The mixin's foreign keys to ``users``. Users are deactivated, never deleted, so these
#: indexes only serve reads that start from a person.
PROVENANCE_USER_FK_COLUMNS: frozenset[str] = frozenset(
    {"created_by_id", "created_on_behalf_of_id", "confirmed_by_id", "confirmed_on_behalf_of_id"}
)


def provenance_table_args(table: str, *, user_indexes: bool = True) -> tuple[CheckConstraint | Index, ...]:
    """The check on ``origin`` and the partial foreign key indexes of a table using :class:`ProvenanceMixin`.

    ``user_indexes=False`` leaves out the indexes of :data:`PROVENANCE_USER_FK_COLUMNS`,
    for a large, write-heavy table that never reads its links by person (``entity_links``).
    """
    columns = [c for c in PROVENANCE_FK_COLUMNS if user_indexes or c not in PROVENANCE_USER_FK_COLUMNS]
    return (
        CheckConstraint(ORIGIN_CHECK_SQL, name=f"ck_{table}_origin"),
        *(Index(f"ix_{table}_{column}", column, postgresql_where=text(f"{column} IS NOT NULL")) for column in columns),
    )
