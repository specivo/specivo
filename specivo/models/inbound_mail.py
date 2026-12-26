"""Inbound mail: the sources mail arrives through, and one row per message received.

The core of incoming mail is generic: it gets a raw message into Specivo,
stores it, deduplicates it and offers it to the registered handlers
(``specivo.services.inbound_mail``). Nothing here assumes the message comes
from a user or concerns an issue: the user, project, issue and journal
columns of ``inbound_messages`` are nullable and filled in by whichever
handler acted on the message.

``mail_sources`` holds the configured ways in (``imap`` polling, an ``http``
endpoint). ``secret`` is a ``secret_box`` token (the IMAP password or the HTTP
bearer secret), never stored in ``config`` and never logged.

``inbound_messages`` is the message log. ``message_id_hash`` is the dedupe
key across every source. No body text is stored in the row: the raw message
is a file under ``MAIL_IN_STORAGE_DIR`` (``raw_path``, cleared when the file is
purged after ``MAIL_IN_RAW_RETENTION_DAYS``), and the row itself is deleted
after ``MAIL_IN_LOG_RETENTION_DAYS``.

``status`` and ``classification`` are closed lists (CHECK constraints).
``reason`` and ``trust_level`` are machine codes that handlers extend (a
helpdesk adds its own), so their CHECK only fixes the format.
"""

from __future__ import annotations

import enum
import re
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base, TimestampMixin


class MailSourceKind(enum.StrEnum):
    """How mail reaches a source."""

    IMAP = "imap"
    HTTP = "http"


class InboundStatus(enum.StrEnum):
    """Where a message is in the pipeline."""

    #: Stored, waiting for the pipeline.
    RECEIVED = "received"
    #: Claimed by a worker (``attempts`` counts the claims).
    PROCESSING = "processing"
    #: A handler acted on it.
    PROCESSED = "processed"
    #: A policy decision refused it; final, never retried.
    REJECTED = "rejected"
    #: Nothing to do: automatic mail, our own mail, or no handler claimed it; final.
    IGNORED = "ignored"
    #: A technical failure; retried while ``next_attempt_at`` is set, final when it is not.
    FAILED = "failed"


#: Statuses a message never leaves on its own.
FINAL_STATUSES: frozenset[InboundStatus] = frozenset(
    {InboundStatus.PROCESSED, InboundStatus.REJECTED, InboundStatus.IGNORED}
)


class InboundReason(enum.StrEnum):
    """Machine-readable inbound mail reasons used by the core and its reply handler."""

    TOKEN_MALFORMED = "token_malformed"  # noqa: S105 - a reason code
    TOKEN_INVALID = "token_invalid"  # noqa: S105 - a reason code
    TOKEN_EXPIRED = "token_expired"  # noqa: S105 - a reason code
    SENDER_MISMATCH = "sender_mismatch"
    AUTH_FAILED = "auth_failed"
    USER_INACTIVE = "user_inactive"
    FEATURE_OFF = "feature_off"
    ISSUE_UNAVAILABLE = "issue_unavailable"
    PERMISSION_DENIED = "permission_denied"
    RATE_LIMITED = "rate_limited"
    EMPTY_REPLY = "empty_reply"
    INVALID_CONTENT = "invalid_content"
    DUPLICATE = "duplicate"

    #: Larger than ``MAIL_IN_MAX_MESSAGE_MB``: only the header fields were kept.
    TOO_LARGE = "too_large"
    #: The message could not be parsed.
    UNPARSEABLE = "unparseable"
    #: The raw file is gone (purged or lost) before the message was processed.
    RAW_MISSING = "raw_missing"
    #: Classified as our own mail or a loop.
    LOOP = "loop"
    #: Classified as a bounce or delivery report.
    BOUNCE = "bounce"
    #: Classified as an automatic reply.
    AUTO_REPLY = "auto_reply"
    #: Classified as mailing-list or bulk mail.
    LIST = "list"
    #: Flagged as spam by the operator's filter.
    SPAM = "spam"
    #: No handler claimed it.
    UNMATCHED = "unmatched"
    #: A handler raised or reported a technical failure; retried.
    HANDLER_ERROR = "handler_error"
    #: A mailbox message the source could not read in several runs (IMAP): passed over, only its metadata kept.
    UNREADABLE = "unreadable"
    #: The pipeline itself failed (database, storage); retried.
    PIPELINE_ERROR = "pipeline_error"
    #: The last allowed attempt failed: no further retry.
    MAX_ATTEMPTS = "max_attempts"


class MailClassification(enum.StrEnum):
    """What kind of mail a message is, decided before any handler sees it."""

    NORMAL = "normal"
    LOOP = "loop"
    BOUNCE = "bounce"
    AUTO_REPLY = "auto_reply"
    LIST = "list"
    SPAM = "spam"


#: Format of ``reason``, ``handler`` and ``trust_level``: a lower-case machine code.
CODE_PATTERN = r"^[a-z][a-z0-9_]{0,39}$"
CODE_RE = re.compile(CODE_PATTERN)

#: Column widths the services cut values to.
MESSAGE_ID_MAX = 998
ADDRESS_MAX = 320
NAME_MAX = 255
SUBJECT_MAX = 255
ERROR_MAX = 500
ENVELOPE_TO_MAX = 20


def _in(column: str, values: type[enum.StrEnum]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v.value}'" for v in values) + ")"


# Final ``failed`` rows (no next attempt) stay out: the index holds only what may still move.
_UNFINISHED = "status IN ('received', 'processing') OR (status = 'failed' AND next_attempt_at IS NOT NULL)"


class MailSource(Base, TimestampMixin):
    """A configured way in for mail: an IMAP mailbox Specivo polls, or an HTTP endpoint an MTA posts to."""

    __tablename__ = "mail_sources"
    __table_args__ = (
        CheckConstraint(_in("kind", MailSourceKind), name="ck_mail_sources_kind"),
        CheckConstraint("storage_share_mb IS NULL OR storage_share_mb >= 0", name="ck_mail_sources_storage_share_mb"),
        UniqueConstraint("token", name="uq_mail_sources_token"),
        Index("ix_mail_sources_created_by_id", "created_by_id", postgresql_where=text("created_by_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    #: URL token of an ``http`` source.
    token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: ``secret_box`` token: the IMAP password or the HTTP bearer secret.
    secret: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Kind-specific settings (no secrets).
    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    #: Kind-specific progress (IMAP: uidvalidity, last_uid).
    state: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    #: The raw mail this source may keep, in MB; None is an equal share of ``MAIL_IN_STORAGE_QUOTA_MB``.
    storage_share_mb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Whether ``Authentication-Results`` headers are read on mail from this source (on for IMAP, off for HTTP).
    trust_auth_results: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    def __repr__(self) -> str:
        return f"<MailSource id={self.id} kind={self.kind!r} name={self.name!r}>"


class InboundMessage(Base):
    """One message received, its classification and the outcome of processing it."""

    __tablename__ = "inbound_messages"
    __table_args__ = (
        UniqueConstraint("message_id_hash", name="uq_inbound_messages_message_id_hash"),
        CheckConstraint(_in("status", InboundStatus), name="ck_inbound_messages_status"),
        CheckConstraint(
            "classification IS NULL OR " + _in("classification", MailClassification),
            name="ck_inbound_messages_classification",
        ),
        CheckConstraint(f"reason IS NULL OR reason ~ '{CODE_PATTERN}'", name="ck_inbound_messages_reason"),
        CheckConstraint(f"handler IS NULL OR handler ~ '{CODE_PATTERN}'", name="ck_inbound_messages_handler"),
        CheckConstraint(
            f"trust_level IS NULL OR trust_level ~ '{CODE_PATTERN}'", name="ck_inbound_messages_trust_level"
        ),
        CheckConstraint("attempts >= 0", name="ck_inbound_messages_attempts"),
        CheckConstraint("raw_size >= 0", name="ck_inbound_messages_raw_size"),
        CheckConstraint(
            "notice_sent_at IS NULL OR (processed_at IS NOT NULL AND classification IS NOT DISTINCT FROM 'normal')",
            name="ck_inbound_messages_notice_sent",
        ),
        # The log (newest first) and the retention purges (oldest first). A B-tree, not a BRIN:
        # the purges delete in batches, and a BRIN bitmap scan would read the deleted ranges again.
        Index("ix_inbound_messages_received_at", "received_at", "id"),
        # The sweeper: the few rows not finished yet.
        Index("ix_inbound_messages_unfinished", "received_at", postgresql_where=text(_UNFINISHED)),
        # Intake: an exact copy of a stored message is always a duplicate.
        Index("ix_inbound_messages_raw_sha256", "raw_sha256"),
        # The raw file purge: only rows that still have a file.
        Index("ix_inbound_messages_raw_kept", "received_at", postgresql_where=text("raw_path IS NOT NULL")),
        Index("ix_inbound_messages_source_id", "source_id", postgresql_where=text("source_id IS NOT NULL")),
        Index(
            "ix_inbound_messages_sender_user_id",
            "sender_user_id",
            postgresql_where=text("sender_user_id IS NOT NULL"),
        ),
        Index("ix_inbound_messages_project_id", "project_id", postgresql_where=text("project_id IS NOT NULL")),
        Index("ix_inbound_messages_issue_id", "issue_id", postgresql_where=text("issue_id IS NOT NULL")),
        Index("ix_inbound_messages_journal_id", "journal_id", postgresql_where=text("journal_id IS NOT NULL")),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source_id: Mapped[int | None] = mapped_column(ForeignKey("mail_sources.id", ondelete="SET NULL"), nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    #: SHA-256 (hex) of the normalized ``Message-ID``, or of the raw bytes when there is none.
    message_id_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    message_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    raw_size: Mapped[int] = mapped_column(Integer, nullable=False)
    #: File name under ``MAIL_IN_STORAGE_DIR``; NULL when nothing was stored or the file was purged.
    raw_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    envelope_from: Mapped[str | None] = mapped_column(String(ADDRESS_MAX), nullable=True)
    envelope_to: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    #: As written in the mail: display only, never trusted.
    from_address: Mapped[str | None] = mapped_column(String(ADDRESS_MAX), nullable=True)
    from_name: Mapped[str | None] = mapped_column(String(NAME_MAX), nullable=True)
    subject: Mapped[str | None] = mapped_column(String(SUBJECT_MAX), nullable=True)
    classification: Mapped[str | None] = mapped_column(String(20), nullable=True)
    #: The parsed authentication results (not the raw header).
    auth_results: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=InboundStatus.RECEIVED.value, server_default=text("'received'")
    )
    reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    handler: Mapped[str | None] = mapped_column(String(40), nullable=True)
    trust_level: Mapped[str | None] = mapped_column(String(40), nullable=True)
    #: Whether its ``Authentication-Results`` headers are read: the delivering source's
    #: ``trust_auth_results`` when it arrived (no source: only when the operator says so).
    trust_auth_results: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    sender_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"), nullable=True)
    issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="SET NULL"), nullable=True)
    journal_id: Mapped[int | None] = mapped_column(ForeignKey("journals.id", ondelete="SET NULL"), nullable=True)
    #: Notes for the admin log (skipped attachments, a requested notice); never body text.
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: When the current attempt claimed the row (``processing``); the sweeper reclaims stale claims.
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: When the sweeper last queued the row; it queues a row again only once this is stale.
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: The class name of the last technical failure; never a message text.
    error: Mapped[str | None] = mapped_column(String(ERROR_MAX), nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notice_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:
        return f"<InboundMessage id={self.id} status={self.status!r} reason={self.reason!r}>"


class InboundReplyTombstone(Base):
    """The replay record of a reply whose message row the log retention deleted.

    Kept until the sender account is deleted because changing the token lifetime
    can make an old reply address valid again. Metadata only.
    """

    __tablename__ = "inbound_reply_tombstones"
    __table_args__ = (
        UniqueConstraint(
            "handler", "sender_user_id", "dedupe_key", name="uq_inbound_reply_tombstones_handler_sender_key"
        ),
        Index("ix_inbound_reply_tombstones_processed_at", "processed_at"),
        # The cascade from users needs an index that leads with the column; the unique key does not.
        Index("ix_inbound_reply_tombstones_sender_user_id", "sender_user_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    handler: Mapped[str] = mapped_column(String(40), nullable=False)
    sender_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String(64), nullable=False)
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class InboundMailAlert(Base):
    """When an administrator alert about incoming mail was last sent (``key`` names the incident)."""

    __tablename__ = "inbound_mail_alerts"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
