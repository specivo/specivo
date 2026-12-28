"""Suggestions about requests: what an agent or the project's model proposes and a person decides.

- ``kind``: ``request`` says that messages nobody marked look like one;
  ``no_reply_needed`` that the open request ``request_id`` needs no reply.
- ``passage_numbers``: the messages it is about, ascending. **No words of the
  chat are kept**: the excerpt a proposer has to give is compared with the
  messages and dropped, so there is nothing here to redact, erase or expire.
- ``status``: ``proposed``, then ``accepted`` or ``rejected``, decided by
  ``decided_by_id`` through ``decided_via_api_key_id``. A decided row stays,
  so the same is not proposed again. For an accepted ``request``,
  ``request_id`` is the request it became.
- ``origin``: ``agent`` or ``llm``, the model in ``origin_detail``.
- ``last_at``: when the last of the messages was sent; retention goes by it.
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
    String,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from specivo.conversations.models.conversation import SCHEMA, in_list
from specivo.models.base import Base, TimestampMixin

KIND_REQUEST = "request"
KIND_NO_REPLY = "no_reply_needed"
SUGGESTION_KINDS: tuple[str, ...] = (KIND_REQUEST, KIND_NO_REPLY)

PROPOSED = "proposed"
ACCEPTED = "accepted"
REJECTED = "rejected"
SUGGESTION_STATUSES: tuple[str, ...] = (PROPOSED, ACCEPTED, REJECTED)

SUGGESTION_ORIGINS: tuple[str, ...] = ("agent", "llm")
DECISION_CHANNELS: tuple[str, ...] = ("browser", "api_key", "login_token")

#: Check constraint SQL, shared by the model and the migration.
CITED_CHECK_SQL = "cardinality(passage_numbers) > 0"
DECIDED_CHECK_SQL = "(status = 'proposed') = (decided_at IS NULL)"
REQUEST_CHECK_SQL = "kind <> 'no_reply_needed' OR request_id IS NOT NULL"

_SOFT_REFERENCES = (
    "proposed_by_id",
    "proposed_via_api_key_id",
    "proposed_agent_session_id",
    "proposed_on_behalf_of_id",
    "decided_by_id",
    "decided_via_api_key_id",
    "decided_on_behalf_of_id",
)


class RequestSuggestion(Base, TimestampMixin):
    """One suggestion; see the module docstring."""

    __tablename__ = "request_suggestions"
    __table_args__ = (
        CheckConstraint(in_list("kind", SUGGESTION_KINDS), name="ck_request_suggestions_kind"),
        CheckConstraint(in_list("status", SUGGESTION_STATUSES), name="ck_request_suggestions_status"),
        CheckConstraint(in_list("origin", SUGGESTION_ORIGINS), name="ck_request_suggestions_origin"),
        CheckConstraint(in_list("decided_channel", DECISION_CHANNELS), name="ck_request_suggestions_channel"),
        CheckConstraint(CITED_CHECK_SQL, name="ck_request_suggestions_cited"),
        CheckConstraint(DECIDED_CHECK_SQL, name="ck_request_suggestions_decided"),
        CheckConstraint(REQUEST_CHECK_SQL, name="ck_request_suggestions_request"),
        Index("ix_request_suggestions_conversation_status", "conversation_id", "status"),
        Index("ix_request_suggestions_request_id", "request_id", postgresql_where=text("request_id IS NOT NULL")),
        # Soft references (no foreign key): a core delete clears them by these (soft_references).
        *(
            Index(f"ix_request_suggestions_{name}", name, postgresql_where=text(f"{name} IS NOT NULL"))
            for name in _SOFT_REFERENCES
        ),
        {"schema": SCHEMA},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    conversation_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.conversations.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    passage_numbers: Mapped[list[int]] = mapped_column(ARRAY(Integer), nullable=False)
    last_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(
        String(12), nullable=False, default=PROPOSED, server_default=text(f"'{PROPOSED}'")
    )
    request_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey(f"{SCHEMA}.requests.id", ondelete="CASCADE"), nullable=True
    )
    origin: Mapped[str] = mapped_column(String(12), nullable=False)
    origin_detail: Mapped[str | None] = mapped_column(String(64), nullable=True)
    proposed_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    proposed_via_api_key_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    proposed_agent_session_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    proposed_on_behalf_of_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    proposed_autonomous: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    decided_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    decided_via_api_key_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    decided_on_behalf_of_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: How it was decided: kept apart from the key, which goes when the key is deleted.
    decided_channel: Mapped[str | None] = mapped_column(String(12), nullable=True)
