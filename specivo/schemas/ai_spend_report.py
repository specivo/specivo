"""Response schemas of the AI spend reports (``GET .../ai-usage/report/``)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field

from specivo.core.exchange import ConversionSummary
from specivo.core.money import format_decimal_plain
from specivo.schemas.ai_usage import AiUsageTokens
from specivo.schemas.exchange_rate import RateUsedOut, UnconvertedGroupOut
from specivo.schemas.money import MoneyOut
from specivo.services.ai_spend_billing import HIDDEN_ACCOUNT
from specivo.services.ai_spend_report_service import HIDDEN_ISSUE, ReportRow, SpendReport


class ReportAmountOut(BaseModel):
    """An amount in the reporting currency, plus what could not be converted (never dropped)."""

    total: MoneyOut
    unconverted: list[UnconvertedGroupOut]

    @classmethod
    def from_summary(cls, summary: ConversionSummary | None) -> ReportAmountOut | None:
        if summary is None:
            return None
        return cls(
            total=MoneyOut.from_money(summary.total.quantize()),
            unconverted=[
                UnconvertedGroupOut(
                    currency=g.currency,
                    reason=g.reason.value,
                    amount=MoneyOut.from_money(g.amount),
                    count=g.count,
                    newest_rate_date=g.newest_rate_date,
                )
                for g in summary.unconverted
            ],
        )


class ReportRowOut(BaseModel):
    """One group of the report.

    ``key`` holds the grouping values (user and project ids, issue ids with
    ``0`` for an issue you cannot see, version and sprint ids, slugs and
    names; ``null`` for none), ``labels`` how to show them (a release or
    sprint of another project than the report's is ``KEY name``).
    """

    key: dict[str, Any]
    labels: dict[str, str]
    period: date | None = Field(description="First day of the period bucket, when grouped by a period")
    seat_only: bool = Field(description="A row holding only unallocated seat cost")
    entries: int
    unpriced_entries: int
    request_count: int
    tokens: AiUsageTokens = Field(description="Per class, the base and long-context buckets summed")
    total_tokens: int = Field(description="Every class of both buckets")
    marginal_spend: ReportAmountOut | None
    api_equivalent_value: ReportAmountOut | None
    allocated_seat_cost: ReportAmountOut | None = Field(description="Null when seat cost is not shown")
    unallocated_seat_cost: ReportAmountOut | None
    total_spend: ReportAmountOut | None = Field(description="Marginal spend plus seat cost")
    leverage: str | None = Field(description="API-equivalent value of subscription usage / seat cost")
    reimbursable: ReportAmountOut | None = Field(
        None,
        description=(
            "Reimbursable share x (allocated seat cost + marginal spend) of employee-paid usage in employer "
            "projects; null when not shown (administrators, or a report of your own usage, with seat cost)"
        ),
    )
    agent_hours: Decimal | None = Field(
        None,
        description=(
            "Measured agent time of the row's entries, summed over every agent thread, in hours (two decimals); "
            "null when no entry of the row has measured time"
        ),
    )
    wall_hours: Decimal | None = Field(
        None,
        description=(
            "Wall clock of the row's entries in hours (two decimals): the length of the union of their active "
            "spans, so parallel work counts once. Not additive: the totals' wall clock is computed over every "
            "entry, not summed from the rows. Null when nothing in the row is measured"
        ),
    )
    measured_entries: int = Field(
        0,
        description="Entries of the row with measured agent time; `entries` minus this have none (unknown, not zero)",
    )

    @classmethod
    def from_row(cls, row: ReportRow) -> ReportRowOut:
        return cls(
            key=row.key,
            labels=row.labels,
            period=row.period,
            seat_only=row.seat_only,
            entries=row.entries,
            unpriced_entries=row.unpriced_entries,
            request_count=row.request_count,
            tokens=AiUsageTokens(**row.tokens),
            total_tokens=row.total_tokens,
            marginal_spend=ReportAmountOut.from_summary(row.marginal),
            api_equivalent_value=ReportAmountOut.from_summary(row.api_equivalent),
            allocated_seat_cost=ReportAmountOut.from_summary(row.seat_allocated),
            unallocated_seat_cost=ReportAmountOut.from_summary(row.seat_unallocated),
            total_spend=ReportAmountOut.from_summary(row.total_spend),
            leverage=format_decimal_plain(row.leverage) if row.leverage is not None else None,
            reimbursable=ReportAmountOut.from_summary(row.reimbursable),
            agent_hours=row.agent_hours,
            wall_hours=row.wall_hours,
            measured_entries=row.measured_entries,
        )


class SpendReportOut(BaseModel):
    """An AI spend report: what was asked, the rows, the totals and the exchange rates used."""

    scope: str = Field(description="'instance' or 'project'")
    project_key: str | None
    date_from: date
    date_to: date
    group_by: list[str]
    period: str | None
    currency: str
    rate_policy: str
    include_seat_cost: bool
    seat_cost_shown: bool
    seat_cost_hidden: bool = Field(
        description="Seat cost was asked for but is left out: you cannot see every entry of the project"
    )
    unallocated_shown: bool
    reimbursable_shown: bool = Field(
        False, description="Whether `reimbursable` is filled: administrators, or a report narrowed to your own usage"
    )
    sort: str
    hidden_issue_key: int = HIDDEN_ISSUE
    hidden_billing_account_key: int = Field(
        HIDDEN_ACCOUNT, description="The billing_account key of personal accounts you may not see"
    )
    rows: list[ReportRowOut] = Field(description="A page of the rows (`offset`, `limit`); the CSV has every row")
    row_count: int = Field(description="Every row of the report; more than `rows` holds when it is a page")
    offset: int = 0
    limit: int | None = None
    totals: ReportRowOut
    payer_totals: list[ReportRowOut] = Field(
        default_factory=list,
        description="The totals per payer (employer, employee, unknown): spend, API-equivalent value, leverage",
    )
    rate_dates: list[date]
    rates_used: list[RateUsedOut]
    agent_time_versions: list[int] = Field(
        default_factory=list,
        description="The active-time definition versions of the measured entries counted (empty: none measured)",
    )

    @classmethod
    def from_report(cls, report: SpendReport, *, offset: int = 0, limit: int | None = None) -> SpendReportOut:
        """The report, its rows from *offset* (*limit* of them; all with None), the totals of every row."""
        page = report.rows[offset : offset + limit if limit is not None else None]
        return cls(
            scope=report.scope,
            project_key=report.project.key if report.project is not None else None,
            date_from=report.date_from,
            date_to=report.date_to,
            group_by=list(report.group_by),
            period=report.period,
            currency=report.currency,
            rate_policy=str(report.rate_policy),
            include_seat_cost=report.include_seat_cost,
            seat_cost_shown=report.seat_cost_shown,
            seat_cost_hidden=report.seat_cost_hidden,
            unallocated_shown=report.unallocated_shown,
            reimbursable_shown=report.reimbursable_shown,
            sort=report.sort,
            rows=[ReportRowOut.from_row(r) for r in page],
            row_count=len(report.rows),
            offset=offset,
            limit=limit,
            totals=ReportRowOut.from_row(report.totals),
            payer_totals=[ReportRowOut.from_row(r) for r in report.payer_totals],
            rate_dates=list(report.rate_dates),
            rates_used=[RateUsedOut.from_used(r) for r in report.rates_used],
            agent_time_versions=list(report.agent_time_versions),
        )


class SpendModelSuggestionOut(BaseModel):
    """A model name for a spend report's model filter: from the price list or the usage the caller may read.

    ``id`` and ``name`` both hold the model name (the filter's value); the
    other names the price list knows it by are in ``aliases``, which the
    filter matches too.
    """

    id: str
    name: str
    provider: str = ""
    aliases: list[str] = Field(default_factory=list)
