"""AI usage entries: tokens a person's AI tools used, a sibling of ``TimeEntry``.

One entry is one bucket of usage: one session x one model x one UTC day. A
reporter updates its bucket in place by sending the full totals again
(``idempotency_key``, scoped per target user). People log entries by hand too.

Two people are named on every entry: ``user_id``, in whose name the usage is
logged (on behalf of), and ``reporter_user_id`` / ``reporter_api_key_id``, the
account and key that wrote it. The reporter columns, ``source`` and the client
name and version never change after the insert.

``payer`` and ``billing_account_id`` say who paid and through which billing
account; ``route`` is the backend the usage went through. Like ``cost_type``
they are snapshots, resolved at write time (``billing_method`` says which
step decided) and again when a billing account changes.

``parent_session_id``, ``unattended`` and ``profile`` say where in an agent's
work the usage happened: under which parent session, in a run nobody
attended (cron, scheduled), for which agent profile.

``active_seconds``, ``active_spans`` and ``active_time_version`` are the
agent time a reporter measured for the bucket: the summed active seconds of
its threads, the union of their active intervals (a ``TSTZMULTIRANGE`` of
half-open ``[start, end)`` ranges) and the definition version used. All three
are ``NULL`` (not measured) or all set; only reporter records set them, and a
resend without them clears them (a record is the complete state of its
bucket).

Costs are a **snapshot at write time** (see ``AiUsageService``):
``price_id`` and ``priced_at`` record which price row was used and at which
instant; editing or adding prices never changes an entry by itself. Only an
administrator's "recompute entries in range" re-prices stored entries, each
at its own ``priced_at``.

Every write to this table, whatever its path, appends its per-day sums to
``ai_usage_daily_delta`` through statement-level triggers in the same
transaction, which a compactor folds into ``ai_usage_daily``
(:mod:`specivo.models.ai_usage_daily`); the budget check and the spend reports
read the two together where they can.

No prompt, code, file path or tool content is ever stored.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ColumnElement,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSTZMULTIRANGE, Range
from sqlalchemy.orm import Mapped, mapped_column, relationship

from specivo.core.ai_billing import BILLING_METHOD_NONE, BILLING_METHODS, ENTRY_PAYERS, PAYER_UNKNOWN
from specivo.core.ai_pricing import TOKEN_CLASSES
from specivo.core.money import Money
from specivo.models.base import Base, TimestampMixin
from specivo.models.money import amount_column, currency_column, money_or_none, money_pair_constraints

#: How an entry was written. Reporter and import entries carry an idempotency
#: key and their token, model and tool columns are locked.
AI_USAGE_SOURCES: tuple[str, ...] = ("manual", "api", "mcp", "reporter", "import")
LOCKED_SOURCES: frozenset[str] = frozenset({"reporter", "import"})

#: How the entry's project and issue were found. ``agent_log``: the issue the
#: reporter read from the agent's own Specivo tool calls. ``mcp_created``: the
#: one issue an unattended session that marked none created. ``manual``: a person
#: moved the entry in Specivo; replays of the bucket never change it again.
AI_USAGE_ATTRIBUTION_METHODS: tuple[str, ...] = (
    "explicit",
    "env",
    "agent_log",
    "mcp_session",
    "mcp_created",
    "commit",
    "branch",
    "repo",
    "manual",
    "none",
)
#: The method of an entry a person moved in Specivo.
MANUAL_ATTRIBUTION = "manual"

#: Who pays for the usage, which decides the marginal cost.
AI_USAGE_COST_TYPES: tuple[str, ...] = ("subscription", "api", "local", "free", "unknown")

#: How the costs were obtained.
AI_USAGE_COST_BASES: tuple[str, ...] = ("calculated", "reported", "manual", "unpriced", "partial")


#: The three measured active time columns are all NULL (not measured) or all set.
ACTIVE_TIME_CHECK = (
    "(active_seconds IS NULL AND active_spans IS NULL AND active_time_version IS NULL)"
    " OR (active_seconds IS NOT NULL AND active_spans IS NOT NULL AND active_time_version IS NOT NULL"
    " AND active_seconds >= 0)"
)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class AiUsageEntryKey(Base):
    """The globally unique identity and idempotency key of an AI usage row."""

    __tablename__ = "ai_usage_entry_keys"
    __table_args__ = (UniqueConstraint("user_id", "idempotency_key", name="uq_ai_usage_entry_keys_user_key"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)


class AiUsageEntry(Base, TimestampMixin):
    """One bucket of AI usage (session x model x UTC day), logged in a user's name."""

    __tablename__ = "ai_usage_entries"

    __table_args__ = (
        CheckConstraint(_in("source", AI_USAGE_SOURCES), name="ck_ai_usage_entries_source"),
        CheckConstraint(
            _in("attribution_method", AI_USAGE_ATTRIBUTION_METHODS), name="ck_ai_usage_entries_attribution_method"
        ),
        CheckConstraint(_in("cost_type", AI_USAGE_COST_TYPES), name="ck_ai_usage_entries_cost_type"),
        CheckConstraint(_in("cost_basis", AI_USAGE_COST_BASES), name="ck_ai_usage_entries_cost_basis"),
        CheckConstraint(_in("payer", ENTRY_PAYERS), name="ck_ai_usage_entries_payer"),
        CheckConstraint(_in("billing_method", BILLING_METHODS), name="ck_ai_usage_entries_billing_method"),
        CheckConstraint(
            f"requested_cost_type IS NULL OR {_in('requested_cost_type', AI_USAGE_COST_TYPES)}",
            name="ck_ai_usage_entries_requested_cost_type",
        ),
        CheckConstraint(
            "source NOT IN ('reporter', 'import') OR idempotency_key IS NOT NULL",
            name="ck_ai_usage_entries_key_required",
        ),
        CheckConstraint("issue_id IS NULL OR project_id IS NOT NULL", name="ck_ai_usage_entries_issue_needs_project"),
        CheckConstraint(
            " AND ".join(f"{c} >= 0" for c in TOKEN_CLASSES) + " AND request_count >= 0",
            name="ck_ai_usage_entries_counts_non_negative",
        ),
        CheckConstraint(
            "ended_at IS NULL OR started_at IS NULL OR ended_at >= started_at",
            name="ck_ai_usage_entries_period",
        ),
        CheckConstraint(
            "subscription_id IS NULL OR cost_type = 'subscription'",
            name="ck_ai_usage_entries_subscription_cost_type",
        ),
        CheckConstraint("revision >= 1", name="ck_ai_usage_entries_revision"),
        # What ingest writes (an object of whole counts): the rollup triggers and ``class_total``
        # cast each value to bigint, so anything else would fail every later write of the row.
        CheckConstraint(
            "long_context IS NULL OR jsonb_typeof(long_context) = 'null' OR (jsonb_typeof(long_context) = 'object' "
            "AND NOT jsonb_path_exists("
            """long_context, 'strict $.* ? (@.type() != "null" && (@.type() != "number" """
            """|| !(@.string() like_regex "^[0-9]{1,13}$")))'))""",
            name="ck_ai_usage_entries_long_context_counts",
        ),
        CheckConstraint(ACTIVE_TIME_CHECK, name="ck_ai_usage_entries_active_time"),
        CheckConstraint(
            "(marginal_amount IS NULL OR marginal_amount >= 0)"
            " AND (api_equivalent_amount IS NULL OR api_equivalent_amount >= 0)"
            " AND (reported_cost_amount IS NULL OR reported_cost_amount >= 0)",
            name="ck_ai_usage_entries_amounts_non_negative",
        ),
        *money_pair_constraints("ai_usage_entries", "marginal", nullable=True, index=False),
        *money_pair_constraints("ai_usage_entries", "api_equivalent", nullable=True, index=False),
        *money_pair_constraints("ai_usage_entries", "reported_cost", nullable=True, index=False),
        Index(
            "uq_ai_usage_entries_user_key",
            "user_id",
            "idempotency_key",
            "usage_date",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        # A write-heavy table: every index is paid for on each reporter push. Migration 0154 says
        # why each of these stays and why the others went (no index on the currencies, the
        # tool, the billing account or excluded_by: their parents are never deleted and no
        # read starts from them; schema guard allow-list).
        # Project and date: also serves (project, date) reads without ``unattended`` (B-tree
        # skip scan over its two values), and the project's ON DELETE CASCADE.
        Index("ix_ai_usage_entries_project_unattended_date", "project_id", "unattended", "usage_date"),
        Index("ix_ai_usage_entries_user_date", "user_id", "usage_date"),
        Index("ix_ai_usage_entries_issue_id", "issue_id"),
        Index("ix_ai_usage_entries_reporter_date", "reporter_user_id", "usage_date"),
        # Counting and recomputing the entries of one model in a period (the price pages).
        Index("ix_ai_usage_entries_model_priced_at", "provider", "model", "priced_at"),
        # API keys are deleted (SET NULL).
        Index("ix_ai_usage_entries_reporter_api_key_id", "reporter_api_key_id"),
        # Subscriptions are deleted (SET NULL); the seat report reads a plan's entries by day.
        Index(
            "ix_ai_usage_entries_subscription_date",
            "subscription_id",
            "usage_date",
            postgresql_where=text("subscription_id IS NOT NULL"),
        ),
        # A price row cannot be deleted or ended before the entries it priced (``price_usage_of``).
        Index("ix_ai_usage_entries_price_id", "price_id"),
        # The agent sessions read model reads a client session's entries by it (built concurrently).
        Index(
            "ix_ai_usage_entries_user_session",
            "user_id",
            "external_session_id",
            postgresql_where=text("external_session_id IS NOT NULL"),
        ),
        {"postgresql_partition_by": "RANGE (usage_date)"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    # -- attribution ---------------------------------------------------------
    project_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=True
    )
    issue_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("issues.id", ondelete="SET NULL"), nullable=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    reporter_user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    reporter_api_key_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True
    )
    source: Mapped[str] = mapped_column(String(10), nullable=False)
    attribution_method: Mapped[str] = mapped_column(String(12), nullable=False, default="none", server_default="none")

    # -- usage ---------------------------------------------------------------
    tool_slug: Mapped[str] = mapped_column(String(50), ForeignKey("ai_tools.slug", ondelete="RESTRICT"), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(50), nullable=True)
    model: Mapped[str] = mapped_column(String(200), nullable=False)
    usage_date: Mapped[date] = mapped_column(Date, primary_key=True, nullable=False)
    # The key table enforces global id uniqueness, including across day edits.
    __mapper_args__ = {"primary_key": [id]}
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    request_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    # -- measured active time (reporter records only; all NULL or all set) ----
    #: Summed active seconds of the bucket's agent threads.
    active_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: The union of the bucket's active intervals, half-open ``[start, end)`` ranges.
    active_spans: Mapped[list[Range[datetime]] | None] = mapped_column(TSTZMULTIRANGE, nullable=True)
    #: The active time definition version the reporter used; stored, never interpreted.
    active_time_version: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)

    # -- tokens --------------------------------------------------------------
    input: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    output: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    cache_write_5m: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    cache_write_1h: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    cache_read: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    reasoning: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    #: Tokens of requests billed at the long-context tier, same keys as above.
    #: Disjoint from the columns above: a request is counted wholly in one of
    #: the two buckets, and the entry's usage is the sum of both.
    long_context: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)

    # -- cost ----------------------------------------------------------------
    cost_type: Mapped[str] = mapped_column(String(12), nullable=False, default="unknown", server_default="unknown")
    subscription_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("ai_subscriptions.id", ondelete="SET NULL"), nullable=True
    )
    price_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("ai_model_prices.id", ondelete="RESTRICT"), nullable=True
    )
    priced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    marginal_amount: Mapped[Decimal | None] = amount_column(nullable=True)
    marginal_currency: Mapped[str | None] = currency_column(nullable=True)
    api_equivalent_amount: Mapped[Decimal | None] = amount_column(nullable=True)
    api_equivalent_currency: Mapped[str | None] = currency_column(nullable=True)
    reported_cost_amount: Mapped[Decimal | None] = amount_column(nullable=True)
    reported_cost_currency: Mapped[str | None] = currency_column(nullable=True)
    cost_basis: Mapped[str] = mapped_column(String(10), nullable=False, default="unpriced", server_default="unpriced")
    #: Who paid and through which billing account: snapshots, set the same way
    #: as ``cost_type`` (see :mod:`specivo.core.ai_billing`).
    billing_account_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("ai_billing_accounts.id", ondelete="SET NULL"), nullable=True
    )
    payer: Mapped[str] = mapped_column(String(8), nullable=False, default=PAYER_UNKNOWN, server_default=PAYER_UNKNOWN)
    #: Which resolution step decided the account and payer (see ``BILLING_METHODS``).
    billing_method: Mapped[str] = mapped_column(
        String(16), nullable=False, default=BILLING_METHOD_NONE, server_default=BILLING_METHOD_NONE
    )
    #: The cost type the record or person asked for (``NULL``: none, so the
    #: account's default or the subscription decided). Kept so that a changed
    #: billing account re-resolves the entry from what was sent.
    requested_cost_type: Mapped[str | None] = mapped_column(String(12), nullable=True)

    # -- context -------------------------------------------------------------
    external_session_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    #: The client's parent session (a subagent's, a branch's, a compression continuation's); opaque.
    parent_session_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    #: A run with nobody in the loop (cron, scheduled); existing and hand-logged entries are attended.
    unattended: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    #: The agent profile or home the usage came from, stored verbatim.
    profile: Mapped[str | None] = mapped_column(String(100), nullable=True)
    git_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: The raw backend id the usage went through (for example a gateway name).
    #: Only selects a billing account; never feeds pricing.
    route: Mapped[str | None] = mapped_column(String(100), nullable=True)
    repo_hint: Mapped[str | None] = mapped_column(String(255), nullable=True)
    client_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    client_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    comments: Mapped[str | None] = mapped_column(Text, nullable=True)

    # -- lifecycle -----------------------------------------------------------
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    excluded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    excluded_by_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    user = relationship("User", foreign_keys=[user_id], lazy="raise")
    reporter = relationship("User", foreign_keys=[reporter_user_id], lazy="raise")
    project = relationship("Project", foreign_keys=[project_id], lazy="raise")
    issue = relationship("Issue", foreign_keys=[issue_id], lazy="raise")

    @property
    def marginal(self) -> Money | None:
        return money_or_none(self.marginal_amount, self.marginal_currency)

    @property
    def api_equivalent(self) -> Money | None:
        return money_or_none(self.api_equivalent_amount, self.api_equivalent_currency)

    @property
    def reported_cost(self) -> Money | None:
        return money_or_none(self.reported_cost_amount, self.reported_cost_currency)

    @property
    def is_locked(self) -> bool:
        """Whether only the project, issue and comments may change (reporter and import entries)."""
        return self.source in LOCKED_SOURCES

    @property
    def is_excluded(self) -> bool:
        return self.excluded_at is not None

    def active_span_pairs(self) -> list[tuple[datetime, datetime]] | None:
        """The measured active spans as sorted ``(start, end)`` pairs in UTC; ``None`` when not measured."""
        if self.active_spans is None:
            return None
        pairs = [
            (span.lower.astimezone(UTC), span.upper.astimezone(UTC))
            for span in self.active_spans
            if span.lower is not None and span.upper is not None
        ]
        return sorted(pairs)

    def tokens(self) -> dict[str, int]:
        """The base bucket only (requests below the long-context threshold)."""
        return {c: int(getattr(self, c)) for c in TOKEN_CLASSES}

    def long_context_tokens(self) -> dict[str, int]:
        """The long-context bucket, every class present (zeros when there is none)."""
        stored = self.long_context or {}
        return {c: int(stored.get(c) or 0) for c in TOKEN_CLASSES}

    def all_tokens(self) -> dict[str, int]:
        """Per-class usage of the entry: the base bucket plus the long-context bucket."""
        long = self.long_context_tokens()
        return {c: n + long[c] for c, n in self.tokens().items()}

    @classmethod
    def class_total(cls, token_class: str) -> ColumnElement[int]:
        """SQL for one class's usage of a row: the column plus the same key of ``long_context``."""
        column: ColumnElement[int] = getattr(cls, token_class)
        long = func.coalesce(cls.long_context[token_class].astext.cast(BigInteger), 0)
        return column + long

    def __repr__(self) -> str:
        return f"<AiUsageEntry id={self.id} user_id={self.user_id} model={self.model!r} date={self.usage_date}>"
