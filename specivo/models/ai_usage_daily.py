"""AI usage per day: the counted ``ai_usage_entries`` summed per day and per report dimension.

One row holds the sums of every counted (not excluded) entry that shares its
key: the UTC day and the columns the budget check and the AI spend reports
group and filter by (:data:`ROLLUP_KEYS`). The issue, the branch, the session,
the source and the measured agent time are not part of it; a report that
needs them reads the entries (:mod:`specivo.services.ai_usage_rollup`).

The table is derived data and is never written by the application. Three
statement-level triggers on ``ai_usage_entries`` (migration 0149) keep it in
step in the same transaction as the write that changes an entry: they sum
the transition tables per key (the rows a statement inserted, the old and
new versions it updated, the rows it deleted) into one signed delta per key
and add it with ``INSERT ... ON CONFLICT DO UPDATE``, so every write path is
covered, the ORM, bulk ``UPDATE`` statements (cost recomputation, billing
re-resolution) and the ``ON DELETE CASCADE`` / ``SET NULL`` of the foreign
keys alike. A key whose last entry goes is deleted. Two transactions adding
to the same key serialise on its row and each adds its own delta, so no
update is lost.

No foreign keys: the rows follow the entries, and a cascade that deletes a
project's entries removes its rows through the same triggers.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import CHAR, BigInteger, Boolean, Date, Identity, Index, Integer, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from specivo.models.base import Base

#: The key columns, named as on ``ai_usage_entries``, in the order of the unique index (day first).
ROLLUP_KEYS: tuple[str, ...] = (
    "usage_date",
    "user_id",
    "project_id",
    "tool_slug",
    "provider",
    "model",
    "cost_type",
    "subscription_id",
    "payer",
    "billing_account_id",
    "billing_method",
    "route",
    "unattended",
    "profile",
    "marginal_currency",
    "api_equivalent_currency",
)

#: Summed amounts: exact, the scale of the entries' ``NUMERIC(20, 8)``, room for any sum.
_SUM = Numeric(28, 8, asdecimal=True)


class AiUsageDaily(Base):
    """The counted AI usage of one day and key (see the module docstring)."""

    __tablename__ = "ai_usage_daily"
    __table_args__ = (
        # NULLS NOT DISTINCT: a NULL project, provider or currency is one key, as GROUP BY treats it.
        Index("uq_ai_usage_daily_key", *ROLLUP_KEYS, unique=True, postgresql_nulls_not_distinct=True),
        # Updated in place on nearly every ingest: room on the page keeps those updates HOT.
        {"postgresql_with": {"fillfactor": "80"}},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)

    # -- key (types as on ai_usage_entries) ------------------------------------
    usage_date: Mapped[date] = mapped_column(Date, nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, nullable=False)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tool_slug: Mapped[str] = mapped_column(String(50), nullable=False)
    provider: Mapped[str | None] = mapped_column(String(50), nullable=True)
    model: Mapped[str] = mapped_column(String(200), nullable=False)
    cost_type: Mapped[str] = mapped_column(String(12), nullable=False)
    subscription_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payer: Mapped[str] = mapped_column(String(8), nullable=False)
    billing_account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    billing_method: Mapped[str] = mapped_column(String(16), nullable=False)
    route: Mapped[str | None] = mapped_column(String(100), nullable=True)
    unattended: Mapped[bool] = mapped_column(Boolean, nullable=False)
    profile: Mapped[str | None] = mapped_column(String(100), nullable=True)
    marginal_currency: Mapped[str | None] = mapped_column(CHAR(3), nullable=True)
    api_equivalent_currency: Mapped[str | None] = mapped_column(CHAR(3), nullable=True)

    # -- sums ------------------------------------------------------------------
    #: Counted entries of the key (a row with none is deleted).
    entries: Mapped[int] = mapped_column(BigInteger, nullable=False)
    #: Of which ``cost_basis = 'unpriced'``.
    unpriced_entries: Mapped[int] = mapped_column(BigInteger, nullable=False)
    request_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    #: Each token class over both buckets (the column plus the same key of ``long_context``).
    input: Mapped[int] = mapped_column(BigInteger, nullable=False)
    output: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cache_write_5m: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cache_write_1h: Mapped[int] = mapped_column(BigInteger, nullable=False)
    cache_read: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reasoning: Mapped[int] = mapped_column(BigInteger, nullable=False)
    #: ``NULL`` exactly when the key's currency is (an entry's amount and currency are set together).
    marginal_amount: Mapped[Decimal | None] = mapped_column(_SUM, nullable=True)
    api_equivalent_amount: Mapped[Decimal | None] = mapped_column(_SUM, nullable=True)

    def __repr__(self) -> str:
        return f"<AiUsageDaily day={self.usage_date} user_id={self.user_id} model={self.model!r} n={self.entries}>"
