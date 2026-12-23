"""Meeting proposals: a summary, decisions, action items and links an agent or a model proposes for a meeting.

``meeting_proposals``
    One proposed item of a meeting (``meeting_id``, ``ON DELETE CASCADE``):
    its ``kind`` (``summary``, ``decision``, ``action_item``, ``link``), the
    ``payload`` as validated and cleaned for that kind
    (``specivo.services.meeting_proposal_payloads``), the passages it cites
    (``passage_numbers``, every one a passage of the meeting when it was
    proposed) and an optional ``quote``, a literal excerpt of them.

    A proposal changes nothing until it is decided: ``status`` is
    ``proposed``, then ``accepted`` or ``rejected``, once. Accepting creates
    the real object through its own service and records it in one of the
    ``result_*`` columns (``ON DELETE SET NULL``: the object can be deleted
    later; the proposal stays as the record of what was proposed). A summary
    has no result row: it is written to ``meetings.summary``. Accepting with
    edits keeps ``payload`` as proposed and stores what was accepted in
    ``decided_payload``.

    Who proposed it: ``origin`` ``agent`` (an API key or MCP) or ``llm`` (the
    project's model, with the model in ``origin_detail``), the actor
    (``proposed_by_id``), key and agent session, and the person acted for
    (``proposed_on_behalf_of_id``) or ``proposed_autonomous``, a snapshot
    taken from the acting principal at write time. Who decided it: the
    ``decided_*`` columns; ``decided_via_api_key_id`` set means an agent
    decided (``agent_confirmed``), ``decided_channel_unknown`` a login token
    (who is known, not that a person was at a browser).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, TimestampMixin

KIND_SUMMARY = "summary"
KIND_DECISION = "decision"
KIND_ACTION_ITEM = "action_item"
KIND_LINK = "link"
KINDS: tuple[str, ...] = (KIND_SUMMARY, KIND_DECISION, KIND_ACTION_ITEM, KIND_LINK)

STATUS_PROPOSED = "proposed"
STATUS_ACCEPTED = "accepted"
STATUS_REJECTED = "rejected"
STATUSES: tuple[str, ...] = (STATUS_PROPOSED, STATUS_ACCEPTED, STATUS_REJECTED)

#: Where a proposal comes from: an agent (an API key or MCP) or the project's own model.
PROPOSAL_ORIGINS: tuple[str, ...] = ("agent", "llm")

QUOTE_MAX = 1000


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


#: Check constraint SQL, shared by the model and the migration.
KIND_CHECK_SQL = _in("kind", KINDS)
STATUS_CHECK_SQL = _in("status", STATUSES)
ORIGIN_CHECK_SQL = _in("origin", PROPOSAL_ORIGINS)
DECIDED_CHECK_SQL = "(status = 'proposed') = (decided_at IS NULL)"
PASSAGES_CHECK_SQL = "cardinality(passage_numbers) > 0"

#: Nullable foreign keys, each with a partial index (most rows hold none of most of them).
OPTIONAL_FKS: tuple[str, ...] = (
    "proposed_by_id",
    "proposed_via_api_key_id",
    "proposed_agent_session_id",
    "proposed_on_behalf_of_id",
    "decided_by_id",
    "decided_via_api_key_id",
    "decided_on_behalf_of_id",
    "result_decision_id",
    "result_issue_id",
    "result_action_item_id",
    "result_passage_link_id",
)


class MeetingProposal(Base, TimestampMixin):
    """One proposed item of a meeting; see the module docstring."""

    __tablename__ = "meeting_proposals"

    __table_args__ = (
        CheckConstraint(KIND_CHECK_SQL, name="ck_meeting_proposals_kind"),
        CheckConstraint(STATUS_CHECK_SQL, name="ck_meeting_proposals_status"),
        CheckConstraint(ORIGIN_CHECK_SQL, name="ck_meeting_proposals_origin"),
        CheckConstraint(DECIDED_CHECK_SQL, name="ck_meeting_proposals_decided"),
        CheckConstraint(PASSAGES_CHECK_SQL, name="ck_meeting_proposals_passages"),
        # A meeting's proposals in order, by status (the list, the open count); the meeting's foreign key.
        Index("ix_meeting_proposals_meeting_id_status", "meeting_id", "status", "id"),
        *(
            Index(f"ix_meeting_proposals_{column}", column, postgresql_where=text(f"{column} IS NOT NULL"))
            for column in OPTIONAL_FKS
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(ForeignKey("meetings.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    passage_numbers: Mapped[list[int]] = mapped_column(ARRAY(Integer), nullable=False)
    quote: Mapped[str | None] = mapped_column(String(QUOTE_MAX), nullable=True)
    status: Mapped[str] = mapped_column(
        String(10), nullable=False, default=STATUS_PROPOSED, server_default=text(f"'{STATUS_PROPOSED}'")
    )
    origin: Mapped[str] = mapped_column(String(12), nullable=False)
    # The model's name for ``llm``; free text, never shown without escaping.
    origin_detail: Mapped[str | None] = mapped_column(String(64), nullable=True)
    proposed_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    proposed_via_api_key_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )
    proposed_agent_session_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_sessions.id", ondelete="SET NULL"), nullable=True
    )
    proposed_on_behalf_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    proposed_autonomous: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    decided_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    decided_via_api_key_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )
    decided_on_behalf_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decided_channel_unknown: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # An import into the transcript, or the delete of a cited passage, made the cited numbers name other
    # words (or none): a redaction of any passage of the meeting then counts for this proposal.
    numbers_unknown: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    # What was accepted, when the accepter edited the payload first.
    decided_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    result_decision_id: Mapped[int | None] = mapped_column(
        ForeignKey("decisions.id", ondelete="SET NULL"), nullable=True
    )
    result_issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="SET NULL"), nullable=True)
    result_action_item_id: Mapped[int | None] = mapped_column(
        ForeignKey("meeting_action_items.id", ondelete="SET NULL"), nullable=True
    )
    result_passage_link_id: Mapped[int | None] = mapped_column(
        ForeignKey("passage_links.id", ondelete="SET NULL"), nullable=True
    )

    def __repr__(self) -> str:
        return f"<MeetingProposal id={self.id} meeting_id={self.meeting_id} kind={self.kind!r} status={self.status!r}>"
