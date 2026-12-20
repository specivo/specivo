"""AI spend reports: AI usage grouped and totalled in one reporting currency, with seat cost allocated.

:meth:`AiSpendReportService.report` answers "who, which models, which tools,
which projects and issues, and how much" for an instance (administrators) or
one project, over a date range, grouped by any of :data:`GROUP_BY` plus an
optional period bucket (:data:`PERIODS`; coarsened past :data:`MAX_PERIODS`
buckets, so no caller can ask for a day per row over three years).

Release and sprint
------------------
``version`` and ``sprint`` are attributes of an entry's issue, not columns of
the entry: the issue's version or sprint now, else its nearest ancestor's
(:mod:`specivo.services.ai_spend_planning`). A version shared with other
projects is one group, labelled with its project's key when it belongs to
another project than the report's. Entries without an issue, on an issue
without one, on an issue the viewer cannot see, or with a version or sprint
of a project the viewer cannot open, form the "none" row.

Rows
----
Only entries the viewer may read (``AiUsageService`` visibility) count;
excluded entries never do. Each row carries the token sums per class, the
requests and entries, and four amounts converted into the reporting currency:

- **marginal spend**: what the usage cost on top of flat-rate plans (the
  entries' snapshot, :mod:`specivo.core.ai_usage`);
- **API-equivalent value**: the same tokens at pay-per-use prices;
- **allocated seat cost**: the share of subscription fees carried by the
  row's entries (below);
- **unallocated seat cost**: fees no entry carries (instance reports only);

plus **total spend** = marginal + seat cost, and **leverage** = the
API-equivalent value of subscription usage / the seat cost, where a seat cost
exists. Amounts without a usable exchange rate are listed per currency and
reason (``ConversionSummary.unconverted``), never dropped; the rates used are
listed with their dates.

Seat allocation
---------------
For each user, month and subscription, the month's prorated fee
(:func:`specivo.core.ai_subscriptions.prorated_fee`, the S6 rule) is spread
over that user's ``subscription`` entries of the month linked to that
subscription, weighted by their API-equivalent value converted into the
subscription's currency (at each entry's date). The weights use **all** of the
user's counted entries of the month, whatever the viewer may see and whatever
the report period, so an entry's share never depends on who looks or which
dates the report covers. A month cut by the report period counts the shares of
the entries inside it. A company seat plan's fee is carried per member: each
member's month is one seat's share for the days they held it, spread over
their own entries linked to the plan; its payer is the plan's account's, the
employer, so it is never reimbursable.

When no entry carries a fee (no linked entries, or none with a value that
converts), the fee is **unallocated**, and so is the fee of a company plan's
seats nobody held (a row without a person). Unallocated seat cost appears only in
instance reports with no filter that a fee cannot match (tool, model,
provider); within the report period it counts the days the period covers.

Seat fees in another currency than the reporting currency are converted at the
rate of the month's last day (today for the running month) under the default
``entry_date`` policy; ``latest`` and a fixed date apply as for any amount.
See :data:`SEAT_RATE_DAY`.

Who sees seat cost
------------------
Subscriptions are private to their holder and administrators. Allocated seat
cost is shown in a project report only to a viewer who reads every entry of
the project (an administrator, or visibility ``all`` with every issue
visible); otherwise the seat measures are left out and ``seat_cost_hidden`` is
set. Unallocated seat cost and fees never appear in project reports, so a
project viewer can see at most the shares carried by that project's entries,
never another user's whole fee. A report of a set of projects (``projects``)
shows seat cost only when the viewer reads every entry of every project in
the set, and never shows unallocated seat cost. No plan name or subscription
detail is part of a report. :meth:`AiSpendReportService.seat_breakdown` groups the same numbers
by plan id too, for the charts (``ai_usage_chart_service``), which name plans
on the instance report only.

Agent time
----------
Each row also carries the measured agent time of its entries
(:mod:`specivo.services.agent_time_service`): ``active_seconds`` (the sum of
every agent thread's active time) and ``wall_seconds`` (the length of the
union of their spans), and ``measured_entries`` (how many entries have
measured time, against the row's ``entries``, so zero can be told from
unknown). They cover exactly the entries the money covers (the same
conditions and visibility), an entry's time counts on its ``usage_date``, and
rows holding only seat cost have none. A union does not add up: the totals'
wall clock is computed over the whole set, and a row summing other rows
(:func:`fold_rows`) has no wall clock (``None``).

Query count
-----------
Bounded whatever the data volume: one grouped query for the rows (per day,
cost type, payer and currencies besides the grouping), one for the
subscription usage seat cost is allocated over (per day, person and plan),
one for the subscriptions and one for the allocation weights, the label
lookups (users, projects, issues, tools), and at most three queries per
currency conversion target (the reporting currency, plus one per subscription
currency the weights must be converted into).

The grouped queries read the daily rollup ``ai_usage_daily``
(:mod:`specivo.services.ai_usage_rollup`) whenever the grouping, the filters
and the viewer's visibility use only its keys, which covers the budget check,
the instance report by any dimension but issue, branch, release and sprint,
and project reports of viewers who read every entry; the rest, and the agent
time, read the entries.
"""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    Date,
    and_,
    any_,
    bindparam,
    case,
    cast,
    exists,
    false,
    func,
    literal,
    or_,
    select,
    true,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.ai_billing import ENTRY_PAYERS, PAYER_EMPLOYEE, PAYER_UNKNOWN
from specivo.core.ai_pricing import TOKEN_CLASSES, normalize_provider
from specivo.core.ai_subscriptions import (
    member_span,
    month_first,
    month_last,
    months_between,
    prorated_fee,
    vacant_charges,
)
from specivo.core.exceptions import AppError, PermissionDeniedError
from specivo.core.exchange import (
    ConversionResult,
    ConversionSummary,
    Converted,
    PolicyKind,
    RatePolicy,
    summarize,
)
from specivo.core.money import Money, format_decimal_plain
from specivo.core.sql_ids import id_in
from specivo.core.utils import utcnow
from specivo.models.ai_subscription import AiSubscription, AiSubscriptionMember
from specivo.models.ai_usage_entry import AI_USAGE_COST_TYPES, AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.project import Project
from specivo.models.role import AI_USAGE_VISIBILITY_ALL
from specivo.models.user import User
from specivo.services.ai_spend_billing import (
    HIDDEN_ACCOUNT,
    PAYER_LABELS,
    PERSONAL_ACCOUNT_LABEL,
    BillingFilter,
    account_names,
    reimbursable_allowed,
    reimburse_factors,
    seat_account_terms,
)
from specivo.services.ai_spend_planning import (
    PLANNING_DIMENSIONS,
    PlanningFilter,
    planning_joins,
    planning_labels,
    planning_visibility,
)
from specivo.services.ai_usage_rollup import grouped_sums, usage_source
from specivo.services.ai_usage_service import AiUsageService, issue_subtree_clause, unpriced_models
from specivo.services.api_key_scope import is_global_admin

if TYPE_CHECKING:
    from specivo.services.exchange_rate_service import ExchangeRateService

#: Dimensions a report can be grouped by, in their canonical order. ``version`` (the release) and
#: ``sprint`` come from the entry's issue (:data:`PLANNING_DIMENSIONS`), the others are entry columns.
GROUP_BY: tuple[str, ...] = (
    "version",
    "sprint",
    "user",
    "project",
    "issue",
    "tool",
    "provider",
    "model",
    "cost_type",
    "branch",
    "attended",
    "profile",
    "payer",
    "billing_account",
    "route",
)
#: Labels of the two ``attended`` rows, keyed by the entry's ``unattended`` flag.
ATTENDED_LABELS: dict[bool, str] = {False: "Attended", True: "Unattended"}
#: Values of the ``attended`` filter, and the ``unattended`` flag each keeps.
ATTENDED_FILTERS: dict[str, bool] = {"attended": False, "unattended": True}
#: The ``profile`` filter value for entries without a profile.
NO_PROFILE = "-"


def attended_filter_value(unattended: Any) -> str:
    """The ``attended`` filter value of an ``unattended`` flag (a row key)."""
    return "unattended" if unattended else "attended"


def session_context_filters(attended: str | None, profile: str | None) -> dict[str, Any]:
    """The ``ReportFilters`` fields of the ``attended`` and ``profile`` filters.

    *attended* is ``attended`` or ``unattended`` (anything else: no filter);
    *profile* a profile name, or ``-`` for entries without one.
    """
    out: dict[str, Any] = {}
    if attended and attended.strip() in ATTENDED_FILTERS:
        out["unattended"] = ATTENDED_FILTERS[attended.strip()]
    if profile and profile.strip():
        if profile.strip() == NO_PROFILE:
            out["without_profile"] = True
        else:
            out["profile"] = profile.strip()[:100]
    return out


#: Period buckets: a UTC day, an ISO week (from Monday) or a calendar month.
PERIODS: tuple[str, ...] = ("day", "week", "month")
#: Row orders: by the grouping key (default), or by total spend, largest first.
SORTS: tuple[str, ...] = ("key", "spend")
#: Longest report range, in days (about three years).
MAX_RANGE_DAYS = 1100
#: Most period buckets a report has: a finer period over a longer range is
#: coarsened (day, then week, then month), whoever asks.
MAX_PERIODS = 120

#: Which day a month's seat fee is converted at under the ``entry_date`` policy:
#: ``"month_end"`` (the month's last day, or today for the running month). An
#: open decision; kept in one place so it is easy to change.
SEAT_RATE_DAY = "month_end"

#: Dimensions an unallocated seat fee can fill (the rest stay empty, so it gets a row of its own).
_SEAT_DIMENSIONS = frozenset({"user", "provider", "cost_type", "subscription", "payer", "billing_account"})
#: Column of each dimension stored on the entry (the planning dimensions are expressions, see ``_dimension_columns``).
_COLUMNS = {
    "user": AiUsageEntry.user_id,
    "project": AiUsageEntry.project_id,
    "issue": AiUsageEntry.issue_id,
    "tool": AiUsageEntry.tool_slug,
    "provider": AiUsageEntry.provider,
    "model": AiUsageEntry.model,
    "cost_type": AiUsageEntry.cost_type,
    "branch": AiUsageEntry.git_branch,
    # Keyed by the ``unattended`` flag: False is the "Attended" row, True the "Unattended" one.
    "attended": AiUsageEntry.unattended,
    "profile": AiUsageEntry.profile,
    "payer": AiUsageEntry.payer,
    # A personal account the viewer may not see is folded into HIDDEN_ACCOUNT ("Personal account").
    "billing_account": AiUsageEntry.billing_account_id,
    "route": AiUsageEntry.route,
    # Internal only (never in GROUP_BY, so no report groups by plan): the charts' seat breakdown.
    "subscription": AiUsageEntry.subscription_id,
    # Internal only: one row per entry, for the drill-down's page of entries (always with ``entry_ids``).
    "entry": AiUsageEntry.id,
}
#: Issue key of entries on an issue the viewer cannot see (their own entries only).
HIDDEN_ISSUE = 0

_SHARE_EXPONENT = Decimal("0.00000001")


def _invalid(message: str, field_name: str) -> AppError:
    return AppError(code="ai_spend_report_invalid", message=message, status_code=422, field=field_name)


def _check_report_args(date_from: date, date_to: date, period: str | None, sort: str, filters: ReportFilters) -> None:
    """422 for a report argument out of range, in the order the fields are checked."""
    if period is not None and period not in PERIODS:
        raise _invalid(f"period must be one of {', '.join(PERIODS)}", "period")
    if sort not in SORTS:
        raise _invalid(f"sort must be one of {', '.join(SORTS)}", "sort")
    if date_to < date_from:
        raise _invalid("The last day cannot be before the first day", "to_date")
    if (date_to - date_from).days + 1 > MAX_RANGE_DAYS:
        raise _invalid(f"A report covers at most {MAX_RANGE_DAYS} days", "to_date")
    if filters.cost_type is not None and filters.cost_type not in AI_USAGE_COST_TYPES:
        raise _invalid(f"cost_type must be one of {', '.join(AI_USAGE_COST_TYPES)}", "cost_type")


def system_conditions(date_from: date, date_to: date, filters: ReportFilters) -> list[Any]:
    """The WHERE conditions of the counted entries of the whole instance (no viewer: the budget check).

    Only the date range, the excluded flag and the filters of
    :meth:`ReportFilters.conditions` (billing, profile, run kind); the filters
    ``AiUsageService._list_conditions`` takes are not supported here.
    """
    return [
        AiUsageEntry.usage_date >= date_from,
        AiUsageEntry.usage_date <= date_to,
        AiUsageEntry.excluded_at.is_(None),
        *filters.conditions(),
    ]


def period_start(day: date, period: str | None) -> date | None:
    """The first day of the *period* bucket holding *day* (None without a period)."""
    if period is None:
        return None
    if period == "day":
        return day
    if period == "week":
        return day - timedelta(days=day.weekday())
    return day.replace(day=1)


def period_end(start: date, period: str) -> date:
    """The last day of the *period* bucket starting on *start*."""
    if period == "day":
        return start
    if period == "week":
        return start + timedelta(days=6)
    return month_last(start.year, start.month)


def coarsen_period(date_from: date, date_to: date, period: str | None) -> str | None:
    """*period*, or the next coarser one while the range would have more than :data:`MAX_PERIODS` buckets."""
    from specivo.services.ai_usage_chart_service import bucket_count

    if period is None:
        return None
    for size in PERIODS[PERIODS.index(period) :]:
        if bucket_count(date_from, date_to, size) <= MAX_PERIODS:
            return size
    return PERIODS[-1]


def parse_group_by(value: str | Iterable[str] | None) -> tuple[str, ...]:
    """Dimensions from ``"user,model"`` or a list; unknown or repeated ones are a 422. Canonical order."""
    if value is None:
        return ()
    items = value.split(",") if isinstance(value, str) else list(value)
    names = [str(v).strip().lower() for v in items if str(v).strip()]
    unknown = [n for n in names if n not in GROUP_BY]
    if unknown:
        raise _invalid(f"group_by takes {', '.join(GROUP_BY)}; not {', '.join(unknown)}", "group_by")
    if len(set(names)) != len(names):
        raise _invalid("Name each group_by dimension once", "group_by")
    return tuple(n for n in GROUP_BY if n in names)


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReportFilters:
    """Narrow the entries a report counts (all optional).

    ``project_id`` and ``unassigned`` (entries without a project) narrow an
    instance report to one project; a project report is one project already.
    ``issue_id`` / ``without_issue`` and ``branch`` / ``without_branch`` keep
    the entries of one issue or branch (or of none); ``version_id`` /
    ``without_version`` and ``sprint_id`` / ``without_sprint`` those of one
    release or sprint (or of none), by the rule of
    :mod:`specivo.services.ai_spend_planning`. The drill-down of the report
    pages sets them; callers resolve keys and visibility first (an issue the
    viewer cannot see is no filter they may use). A release or sprint id the
    viewer may not see matches nothing by itself. ``unattended`` ``True`` /
    ``False`` keeps unattended / attended usage; ``profile`` /
    ``without_profile`` the entries of one agent profile (or of none).
    ``payer``, ``billing_account_id`` / ``without_billing_account``,
    ``route`` / ``without_route`` and ``organization`` (personal entries left
    out) are the billing filters (:class:`specivo.services.ai_spend_billing.BillingFilter`);
    callers resolve a billing account the viewer may not see to -1.
    """

    user_id: int | None = None
    tool: str | None = None
    model: str | None = None
    provider: str | None = None
    cost_type: str | None = None
    project_id: int | None = None
    unassigned: bool = False
    issue_id: int | None = None
    without_issue: bool = False
    branch: str | None = None
    without_branch: bool = False
    version_id: int | None = None
    without_version: bool = False
    sprint_id: int | None = None
    without_sprint: bool = False
    unattended: bool | None = None
    profile: str | None = None
    without_profile: bool = False
    payer: str | None = None
    billing_account_id: int | None = None
    without_billing_account: bool = False
    route: str | None = None
    without_route: bool = False
    organization: bool = False
    #: Internal: only these entries (the sessions page of the drill-down prices its page of entries).
    entry_ids: tuple[int, ...] | None = None
    #: The entries of this issue and of every issue below it (the issue page's AI usage tab).
    issue_tree_id: int | None = None

    @property
    def planning(self) -> PlanningFilter:
        """The release and sprint filters."""
        return PlanningFilter(
            version_id=self.version_id,
            without_version=self.without_version,
            sprint_id=self.sprint_id,
            without_sprint=self.without_sprint,
        )

    @property
    def billing(self) -> BillingFilter:
        """The payer, billing account, route and scope filters."""
        return BillingFilter(
            payer=self.payer,
            billing_account_id=self.billing_account_id,
            without_billing_account=self.without_billing_account,
            route=self.route,
            without_route=self.without_route,
            organization=self.organization,
        )

    @property
    def excludes_seats(self) -> bool:
        """Whether a fee cannot match these filters (it has no tool, model, project, issue, branch, release,
        profile, and is neither attended nor not)."""
        narrowed = (
            self.project_id is not None
            or self.unassigned
            or self.issue_id is not None
            or self.without_issue
            or bool(self.branch)
            or self.without_branch
            or self.entry_ids is not None
            or self.issue_tree_id is not None
            or self.planning.active
            or self.unattended is not None
            or bool(self.profile)
            or self.without_profile
            or self.billing.active
        )
        return (
            narrowed or bool(self.tool or self.model or self.provider) or self.cost_type not in (None, "subscription")
        )

    def conditions(self) -> list[Any]:
        """The WHERE conditions of the filters ``AiUsageService._list_conditions`` does not take."""
        out: list[Any] = []
        if self.project_id is not None:
            out.append(AiUsageEntry.project_id == self.project_id)
        if self.unassigned:
            out.append(AiUsageEntry.project_id.is_(None))
        if self.entry_ids is not None:
            out.append(id_in(AiUsageEntry.id, list(self.entry_ids)))
        if self.issue_tree_id is not None:
            out.append(issue_subtree_clause(self.issue_tree_id))
        if self.unattended is not None:
            out.append(AiUsageEntry.unattended.is_(self.unattended))
        if self.profile:
            out.append(AiUsageEntry.profile == self.profile)
        if self.without_profile:
            out.append(AiUsageEntry.profile.is_(None))
        out.extend(self.billing.conditions())
        return out

    def cache_parts(self) -> list[Any]:
        """Every filter, for a cache key."""
        return [
            self.user_id,
            self.tool,
            self.model,
            self.provider,
            self.cost_type,
            self.project_id,
            self.unassigned,
            self.issue_id,
            self.without_issue,
            self.branch,
            self.without_branch,
            list(self.entry_ids) if self.entry_ids is not None else None,
            self.issue_tree_id,
            self.version_id,
            self.without_version,
            self.sprint_id,
            self.without_sprint,
            self.unattended,
            self.profile,
            self.without_profile,
            *self.billing.cache_parts(),
        ]


@dataclass
class ReportRow:
    """One group of a report: its key, measures and amounts in the reporting currency.

    ``key`` maps each grouping dimension to its value (user and project ids,
    issue ids with :data:`HIDDEN_ISSUE` for issues the viewer cannot see,
    slugs and names; ``None`` for none). ``seat_only`` marks a row holding only
    unallocated seat cost, grouped by dimensions a fee cannot fill.
    """

    key: dict[str, Any]
    period: date | None
    seat_only: bool = False
    labels: dict[str, str] = field(default_factory=dict)
    entries: int = 0
    unpriced_entries: int = 0
    request_count: int = 0
    #: Per class, both token buckets (base and long-context) summed.
    tokens: dict[str, int] = field(default_factory=lambda: dict.fromkeys(TOKEN_CLASSES, 0))
    marginal: ConversionSummary | None = None
    api_equivalent: ConversionSummary | None = None
    seat_allocated: ConversionSummary | None = None
    seat_unallocated: ConversionSummary | None = None
    total_spend: ConversionSummary | None = None
    #: The API-equivalent value of the row's subscription usage (the leverage numerator), with seat cost only.
    seat_api: ConversionSummary | None = None
    leverage: Decimal | None = None
    #: What employees may have reimbursed: share x (allocated seat cost + marginal); None when not shown.
    reimbursable: ConversionSummary | None = None
    #: Measured agent time of the row's entries: summed active seconds, and the length of the union of their
    #: spans (None for a row summing other rows, where a union cannot be added up), and the measured entries.
    active_seconds: int = 0
    wall_seconds: int | None = 0
    measured_entries: int = 0
    # Conversion results gathered while the rows are built.
    _results: dict[str, list[ConversionResult]] = field(default_factory=lambda: defaultdict(list))

    @property
    def total_tokens(self) -> int:
        return sum(self.tokens.values())

    @property
    def measured(self) -> bool:
        """Whether some entry of the row has measured agent time."""
        return self.measured_entries > 0

    @property
    def agent_hours(self) -> Decimal | None:
        """Summed agent time in decimal hours (two places); None when nothing in the row is measured."""
        return _hours(self.active_seconds) if self.measured else None

    @property
    def wall_hours(self) -> Decimal | None:
        """Wall-clock hours (two places); None when nothing is measured or the row sums other rows."""
        return _hours(self.wall_seconds) if self.measured and self.wall_seconds is not None else None


def _hours(seconds: int) -> Decimal:
    return (Decimal(seconds) / 3600).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass
class PersonUsage:
    """What one person used in a report's entries: tools (slugs), cost types and plan ids."""

    tools: list[str] = field(default_factory=list)
    cost_types: set[str] = field(default_factory=set)
    subscription_ids: set[int] = field(default_factory=set)


@dataclass
class DrillFacts:
    """See :meth:`AiSpendReportService.drill_facts`."""

    people: int = 0
    #: Days with an entry.
    days: int = 0
    #: People per value of the grouped dimension (raw keys: ids, slugs, names; None for none).
    people_by_key: dict[Any, int] = field(default_factory=dict)
    #: Per user id.
    usage: dict[int, PersonUsage] = field(default_factory=dict)


@dataclass
class SpendReport:
    """A whole report: what was asked, the rows and the totals."""

    scope: str
    project: Project | None
    date_from: date
    date_to: date
    group_by: tuple[str, ...]
    period: str | None
    currency: str
    rate_policy: RatePolicy
    include_seat_cost: bool
    seat_cost_shown: bool
    seat_cost_hidden: bool
    unallocated_shown: bool
    sort: str
    filters: ReportFilters
    rows: list[ReportRow]
    totals: ReportRow
    #: Models of the unpriced entries counted, most entries first (a few).
    unpriced_models: list[tuple[str, int]] = field(default_factory=list)
    #: The period asked for, when it was coarsened into ``period`` (see :func:`coarsen_period`).
    requested_period: str | None = None
    #: Whether the reimbursable measure is shown (see :func:`specivo.services.ai_spend_billing.reimbursable_allowed`).
    reimbursable_shown: bool = False
    #: The totals per payer (employer, employee, unknown; those with usage or seat cost), finished like a row.
    payer_totals: list[ReportRow] = field(default_factory=list)
    #: The active-time definition versions of the measured entries counted, ascending.
    agent_time_versions: tuple[int, ...] = ()

    @property
    def agent_time_shown(self) -> bool:
        """Whether some row has measured agent time (views leave the two measures out otherwise)."""
        return self.totals.measured

    @property
    def rate_dates(self) -> tuple[date, ...]:
        dates: set[date] = set()
        for summary in (self.totals.marginal, self.totals.api_equivalent, self.totals.total_spend):
            if summary is not None:
                dates.update(summary.rate_dates)
        return tuple(sorted(dates))

    @property
    def rates_used(self) -> list[Any]:
        seen: dict[tuple[Any, ...], Any] = {}
        for summary in (self.totals.marginal, self.totals.api_equivalent, self.totals.total_spend):
            for used in summary.rates_used if summary is not None else ():
                seen.setdefault((used.from_currency, used.to_currency, used.rate, used.rate_date, used.method), used)
        return sorted(seen.values(), key=lambda r: (r.from_currency, r.rate_date or date.min))


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class AiSpendReportService:
    """Build AI spend reports (see the module docstring)."""

    def __init__(self) -> None:
        self._usage = AiUsageService()

    async def report(  # noqa: PLR0913
        self,
        session: AsyncSession,
        viewer: User,
        *,
        project: Project | None,
        date_from: date,
        date_to: date,
        group_by: Sequence[str] = ("user",),
        period: str | None = None,
        currency: str | None = None,
        rate_policy: str | RatePolicy | None = None,
        include_seat_cost: bool = True,
        filters: ReportFilters | None = None,
        sort: str = "key",
        projects: Sequence[Project] | None = None,
        with_agent_time: bool = True,
    ) -> SpendReport:
        """The report of *project* (None: the whole instance, administrators only) from *date_from* to *date_to*.

        Dates are UTC days, both included. *currency* defaults to the
        project's (or the instance's) reporting currency; *rate_policy* to
        ``entry_date`` with the instance's maximum rate age. 403 for an
        instance report by anyone but an administrator; 422 for bad
        parameters.

        *projects* (with no *project*) reports a set of projects together:
        scope ``projects``. Each project must be reachable by *viewer* and
        counts only the entries *viewer* may read there, exactly as in its
        own report. Amounts are in the instance's reporting currency. Seat
        cost is shown only when *viewer* reads every entry of every project in
        the set (:meth:`sees_every_entry`), otherwise it is left out for the
        whole report; unallocated seat cost never appears.

        With *with_agent_time* (the default) rows and totals carry the
        measured agent time of their entries (see the module docstring);
        callers that do not show it pass False and save its queries.
        """
        return await self._report(
            session,
            viewer,
            project=project,
            date_from=date_from,
            date_to=date_to,
            dims=parse_group_by(group_by),
            period=period,
            currency=currency,
            rate_policy=rate_policy,
            include_seat_cost=include_seat_cost,
            filters=filters,
            sort=sort,
            projects=projects,
            with_agent_time=with_agent_time,
        )

    async def seat_breakdown(
        self,
        session: AsyncSession,
        viewer: User,
        *,
        project: Project | None,
        date_from: date,
        date_to: date,
        period: str,
        currency: str,
        rate_policy: str | RatePolicy | None = None,
        filters: ReportFilters | None = None,
    ) -> SpendReport:
        """The report rows per *period*, user and subscription, for the AI usage charts.

        The same rules as :meth:`report` (who may see seat cost, allocation,
        unallocated fees in instance reports), grouped by subscription too, so
        the charts can sum seat cost per period and per plan and person. Not a
        public grouping: plan ids never leave the server, the caller decides
        which plan details the reader may see.
        """
        return await self._report(
            session,
            viewer,
            project=project,
            date_from=date_from,
            date_to=date_to,
            dims=("user", "subscription"),
            period=period,
            currency=currency,
            rate_policy=rate_policy,
            include_seat_cost=True,
            filters=filters,
            sort="key",
        )

    async def _report(  # noqa: PLR0913
        self,
        session: AsyncSession,
        viewer: User | None,
        *,
        project: Project | None,
        date_from: date,
        date_to: date,
        dims: tuple[str, ...],
        period: str | None,
        currency: str | None,
        rate_policy: str | RatePolicy | None,
        include_seat_cost: bool,
        filters: ReportFilters | None,
        sort: str,
        projects: Sequence[Project] | None = None,
        holder: bool = False,
        with_agent_time: bool = False,
    ) -> SpendReport:
        from specivo.services.exchange_rate_service import ExchangeRateService

        filters = filters or ReportFilters()
        _check_report_args(date_from, date_to, period, sort, filters)
        requested_period = period
        period = coarsen_period(date_from, date_to, period)
        # No viewer: the budget check (``budget_spend``), every counted entry of the instance.
        if viewer is None:
            project_set = None
        elif holder:
            # A person's own usage across every project (reimbursement claims): no admin check, since the
            # conditions keep the viewer's own entries only, all of which they may read.
            if project is not None or projects is not None or filters.user_id != viewer.id:
                raise _invalid("A holder report covers the viewer's own usage in every project", "user_id")
            project_set = None
        else:
            project_set = await self._resolve_scope(session, viewer, project, projects)

        rates = ExchangeRateService()
        # The budget check (no viewer) measures in a budget's stored currency, even one switched off since.
        chosen = currency if viewer is not None else None
        policy, target = await self._policy_and_currency(session, rates, project, rate_policy, chosen)
        if viewer is None and currency:
            target = currency

        if viewer is None:
            seats_allowed, reimbursable_shown = True, False
        else:
            seats_allowed = await self._seats_allowed(session, viewer, project, project_set, date_from, date_to)
        seat_shown = include_seat_cost and seats_allowed
        unallocated_shown = seat_shown and project is None and project_set is None and not filters.excludes_seats
        if viewer is None:
            conditions = system_conditions(date_from, date_to, filters)
        else:
            reimbursable_shown = reimbursable_allowed(viewer, filters.user_id, seat_shown)
            conditions = await self.conditions(session, viewer, project, date_from, date_to, filters)
            if project_set is not None:
                conditions.append(await self._set_clause(session, viewer, project_set))
        dim_columns, laterals = await self._dimension_columns(session, viewer, dims)
        raw, seat_raw = await self._grouped_rows(
            session, conditions, dims, dim_columns, laterals, with_accounts=reimbursable_shown, with_seats=seat_shown
        )
        if reimbursable_shown:
            factors = await reimburse_factors(session, ((r["payer"], r["account"], r["project_ref"]) for r in raw))
            for r in raw:
                r["reimburse"] = factors.get((r["account"], r["project_ref"]))
        builder = await self._usage_rows(session, viewer, raw, dims, period, seat_raw)

        seat_items: list[_SeatItem] = []
        if seat_shown:
            seat_items = await self._seat_items(
                session,
                builder,
                seat_raw,
                date_from=date_from,
                date_to=date_to,
                user_id=filters.user_id,
                unallocated=unallocated_shown,
            )

        await self._convert(session, rates, builder, seat_items, target, policy, gross_seats=holder)
        rows = builder.rows()
        totals = _totals_row(rows)
        payer_totals = builder.payer_rows()
        timed = with_agent_time and viewer is not None and not holder
        versions = (
            await self._agent_time(session, builder, conditions, dims, dim_columns, laterals, period, rows, totals)
            if timed
            else ()
        )
        # Nothing to reimburse without employee-paid usage: the measure is left out rather than always 0.
        reimbursable_shown = reimbursable_shown and any(r.key["payer"] == PAYER_EMPLOYEE for r in payer_totals)
        for row in [*rows, totals, *payer_totals]:
            _finish(row, target, seat_shown, reimbursable_shown)
        if viewer is not None:
            await self._label(session, viewer, project, rows, dims)
        rows.sort(key=_sort_key(dims, period, sort))
        missing = await unpriced_models(session, conditions) if totals.unpriced_entries else []
        return SpendReport(
            scope="project" if project is not None else "projects" if project_set is not None else "instance",
            project=project,
            date_from=date_from,
            date_to=date_to,
            group_by=dims,
            period=period,
            currency=target,
            rate_policy=policy,
            include_seat_cost=include_seat_cost,
            seat_cost_shown=seat_shown,
            seat_cost_hidden=include_seat_cost and not seats_allowed,
            unallocated_shown=unallocated_shown,
            sort=sort,
            filters=filters,
            rows=rows,
            totals=totals,
            unpriced_models=missing,
            requested_period=requested_period if requested_period != period else None,
            reimbursable_shown=reimbursable_shown,
            payer_totals=payer_totals,
            agent_time_versions=versions,
        )

    async def _agent_time(
        self,
        session: AsyncSession,
        builder: _RowBuilder,
        conditions: list[Any],
        dims: tuple[str, ...],
        dim_columns: dict[str, Any],
        laterals: list[Any],
        period: str | None,
        rows: list[ReportRow],
        totals: ReportRow,
    ) -> tuple[int, ...]:
        """Fill the measured agent time of *rows*, *totals* and the payer totals; the definition versions present.

        The same *conditions* as the money, so the time covers exactly the
        rows' entries. One query when nothing is measured; otherwise two more
        for the rows (counts and the wall clock per group, through
        :meth:`AgentTimeService.grouped`), and two for the payer totals when
        they are shown. The totals' wall clock is the union over every entry.
        Issues and billing accounts the viewer cannot see are folded into the
        same hidden key as the money's (:meth:`_usage_rows`), inside the query,
        so the hidden row's wall clock is the union of its entries too.
        """
        from specivo.services.agent_time_service import AgentTimeService

        times = AgentTimeService()
        total = await times.totals(session, conditions)
        totals.active_seconds, totals.wall_seconds = total.active_seconds, total.wall_seconds
        totals.measured_entries = total.measured_entries
        if not total.measured:
            return ()
        exprs: list[Any] = [_period_column(period)] if period is not None else []
        exprs += [_time_group_column(d, dim_columns[d], builder) for d in dims]
        groups: dict[tuple[Any, ...], Any] = {(): total}
        if exprs:
            groups = (await times.grouped(session, conditions, exprs, laterals=laterals, with_total=False)).groups
        for row in rows:
            if row.seat_only:
                continue
            key = ((row.period,) if period is not None else ()) + tuple(row.key.get(d) for d in dims)
            found = groups.get(key)
            if found is not None:
                row.active_seconds, row.wall_seconds = found.active_seconds, found.wall_seconds
                row.measured_entries = found.measured_entries
        # One payer total covers every entry (it is the total); several need their own unions.
        payer_totals = builder.payer_rows()
        by_payer: dict[tuple[Any, ...], Any] = {}
        if len(payer_totals) == 1:
            by_payer = {(payer_totals[0].key["payer"],): total}
        elif payer_totals:
            payer = func.coalesce(AiUsageEntry.payer, PAYER_UNKNOWN)
            by_payer = (await times.grouped(session, conditions, [payer], with_total=False)).groups
        if by_payer:
            for row in payer_totals:
                found = by_payer.get((row.key["payer"],))
                if found is not None:
                    row.active_seconds, row.wall_seconds = found.active_seconds, found.wall_seconds
                    row.measured_entries = found.measured_entries
        return total.versions

    async def report_conditions(
        self,
        session: AsyncSession,
        viewer: User,
        *,
        project: Project | None,
        date_from: date,
        date_to: date,
        projects: Sequence[Project] | None = None,
        filters: ReportFilters | None = None,
    ) -> list[Any]:
        """The WHERE conditions of the entries :meth:`report` counts for these arguments, visibility included.

        Runs the report's access checks first (403 for an instance report by
        anyone but an administrator), so a caller that needs other measures of
        the same entries (the dashboard's agent time) reads exactly what the
        report would.
        """
        filters = filters or ReportFilters()
        project_set = await self._resolve_scope(session, viewer, project, projects)
        conditions = await self.conditions(session, viewer, project, date_from, date_to, filters)
        if project_set is not None:
            conditions.append(await self._set_clause(session, viewer, project_set))
        return conditions

    async def _resolve_scope(
        self,
        session: AsyncSession,
        viewer: User,
        project: Project | None,
        projects: Sequence[Project] | None,
    ) -> list[Project] | None:
        """Check *viewer* may read the report's scope; the de-duplicated project set, or None for one project or all."""
        from specivo.services.project_service import ProjectService

        if projects is not None:
            if project is not None:
                raise _invalid("Give one project or a set of projects, not both", "project")
            project_set = list({p.id: p for p in projects}.values())
            for member in project_set:
                await ProjectService().require_project_access(session, member, viewer)
            return project_set
        if project is None:
            if not is_global_admin(viewer):
                raise PermissionDeniedError("Only administrators can see the instance AI spend report")
        else:
            await ProjectService().require_project_access(session, project, viewer)
        return None

    @staticmethod
    async def _policy_and_currency(
        session: AsyncSession,
        rates: ExchangeRateService,
        project: Project | None,
        rate_policy: str | RatePolicy | None,
        currency: str | None,
    ) -> tuple[RatePolicy, str]:
        """The rate policy (the instance's maximum rate age by default) and the currency the report is in."""
        from specivo.services.currency_service import CurrencyService
        from specivo.services.exchange_rate_service import parse_policy

        if isinstance(rate_policy, RatePolicy):
            policy = rate_policy
        else:
            policy = parse_policy(rate_policy, (await rates.get_settings(session)).max_age_days)
        if currency:
            target = (await CurrencyService().require_selectable(session, currency, field="currency")).code
        else:
            target = await CurrencyService().reporting_currency_for(session, project)
        return policy, target

    async def _seats_allowed(
        self,
        session: AsyncSession,
        viewer: User,
        project: Project | None,
        project_set: list[Project] | None,
        date_from: date,
        date_to: date,
    ) -> bool:
        """Whether *viewer* may see seat cost (see the module docstring): they read every entry of the scope."""
        if project_set is not None:
            for member in project_set:
                if not await self.sees_every_entry(session, viewer, member, date_from, date_to):
                    return False
            return True
        if project is None:
            return True
        return await self.sees_every_entry(session, viewer, project, date_from, date_to)

    async def _usage_rows(
        self,
        session: AsyncSession,
        viewer: User | None,
        raw: list[dict[str, Any]],
        dims: tuple[str, ...],
        period: str | None,
        seat_raw: Sequence[dict[str, Any]] = (),
    ) -> _RowBuilder:
        """A row builder holding the usage of *raw*, issues and billing accounts *viewer* cannot see folded
        into one hidden key each (an issue you cannot see, "Personal account"), in *seat_raw* too, so a seat
        share finds its row. Nothing is folded without a viewer (the budget check)."""
        builder = _RowBuilder(dims, period)
        if viewer is None:
            for r in raw:
                builder.add_usage(r)
            return builder
        both = [*raw, *seat_raw]
        visible_issues = await self._visible_issues(session, viewer, {r["issue"] for r in both if r["issue"]})
        names: dict[int, str | None] = {}
        if "billing_account" in dims:
            names = await account_names(session, viewer, {r["billing_account"] for r in both})
        builder.visible_issues = visible_issues
        builder.visible_accounts = {a for a, n in names.items() if a is not None and n is not None}
        # A dict in both lists (one list read for both) is folded twice, to the same key.
        _fold_hidden(both, dims, visible_issues, names)
        for r in raw:
            builder.add_usage(r)
        return builder

    async def _set_clause(self, session: AsyncSession, viewer: User, projects: list[Project]) -> ColumnElement[bool]:
        """Entries of *projects* that *viewer* may read, each project by its own rule (``visible_entries_clause``)."""
        if not projects:
            return false()
        parts: list[ColumnElement[bool]] = []
        for member in projects:
            clause = await self._usage.visible_entries_clause(session, viewer, member)
            in_project = AiUsageEntry.project_id == member.id
            parts.append(in_project if clause is None else and_(in_project, clause))
        return or_(*parts)

    async def conditions(
        self,
        session: AsyncSession,
        viewer: User,
        project: Project | None,
        date_from: date | None,
        date_to: date | None,
        filters: ReportFilters,
    ) -> list[Any]:
        """The WHERE conditions of the counted entries a report of *viewer* covers (visibility included)."""
        conditions = await self._usage._list_conditions(
            session,
            viewer,
            project=project,
            user_id=filters.user_id,
            date_from=date_from,
            date_to=date_to,
            tool=filters.tool,
            model=filters.model,
            provider=filters.provider,
            cost_type=filters.cost_type,
            issue_id=filters.issue_id,
            without_issue=filters.without_issue,
            branch=filters.branch,
            without_branch=filters.without_branch,
            excluded=False,
            planning=filters.planning,
        )
        return [*conditions, *filters.conditions()]

    @staticmethod
    async def _dimension_columns(
        session: AsyncSession, viewer: User | None, dims: Collection[str]
    ) -> tuple[dict[str, Any], list[Any]]:
        """The SQL expression of each of *dims*, and the laterals they need joined (``outerjoin(l, true())``).

        Entry columns need none; the release and the sprint, as *viewer* may
        see them, are one ``LEFT JOIN LATERAL`` each
        (:func:`specivo.services.ai_spend_planning.planning_joins`).
        """
        columns: dict[str, Any] = {d: _COLUMNS[d] for d in dims if d in _COLUMNS}
        planned = [d for d in dims if d in PLANNING_DIMENSIONS]
        if not planned:
            return columns, []
        if viewer is None:
            raise _invalid("Releases and sprints are grouped for a viewer only", "group_by")
        visibility = await planning_visibility(session, viewer)
        joined, laterals = planning_joins(planned, AiUsageEntry.issue_id, visibility)
        return {**columns, **joined}, laterals

    async def entry_spend(
        self,
        session: AsyncSession,
        viewer: User,
        *,
        project: Project | None,
        date_from: date,
        date_to: date,
        entry_ids: Sequence[int],
        currency: str | None = None,
        rate_policy: str | RatePolicy | None = None,
        include_seat_cost: bool = True,
    ) -> dict[int, ReportRow]:
        """The report row of each of *entry_ids* (a page of entries), by entry id.

        The same rules as :meth:`report`: an entry's seat share is its part
        of its holder's fee for the month (weighted over all of the holder's
        entries of the month), shown only to a viewer who may see seat cost.
        Bounded by the page: the caller passes at most one page of ids.
        """
        if not entry_ids:
            return {}
        report = await self._report(
            session,
            viewer,
            project=project,
            date_from=date_from,
            date_to=date_to,
            dims=("entry",),
            period=None,
            currency=currency,
            rate_policy=rate_policy,
            include_seat_cost=include_seat_cost,
            filters=ReportFilters(entry_ids=tuple(entry_ids)),
            sort="key",
        )
        return {int(r.key["entry"]): r for r in report.rows if r.key.get("entry") is not None}

    async def holder_entry_spend(
        self,
        session: AsyncSession,
        holder: User,
        *,
        date_from: date,
        date_to: date,
        filters: ReportFilters,
        currency: str | None = None,
        rate_policy: str | RatePolicy | None = None,
    ) -> SpendReport:
        """*holder*'s own usage in every project, one row per entry, with seat cost and the reimbursable amount.

        The report a reimbursement claim is built from: ``filters.user_id``
        must be *holder* (422 otherwise), so it never shows anybody else's
        usage and needs no administrator. Seat shares and the reimbursable
        amount follow the same rules as :meth:`report` (``reimbursable_allowed``
        holds for a person's own usage). The caller refuses a project-limited
        API key, under which the holder would read only some of their entries.
        """
        return await self._report(
            session,
            holder,
            project=None,
            date_from=date_from,
            date_to=date_to,
            dims=("entry",),
            period=None,
            currency=currency,
            rate_policy=rate_policy,
            include_seat_cost=True,
            filters=filters,
            sort="key",
            holder=True,
        )

    async def budget_spend(
        self,
        session: AsyncSession,
        *,
        date_from: date,
        date_to: date,
        currency: str,
    ) -> SpendReport:
        """Spend per billing account (rows keyed by ``billing_account``) and per payer (``payer_totals``) over
        every counted entry, whoever may read it: what the AI spend budgets measure.

        The instance report's own rules (seat cost allocated and unallocated,
        conversion at each amount's day under the default ``entry_date``
        policy), without a viewer: no visibility narrowing and no hidden
        accounts, because budgets and their alerts are about the account or
        payer as a whole. Callers decide who may see the numbers
        (:mod:`specivo.services.ai_spend_budget_service`). One report whatever
        the number of budgets in *currency*.
        """
        return await self._report(
            session,
            None,
            project=None,
            date_from=date_from,
            date_to=date_to,
            dims=("billing_account",),
            period=None,
            currency=currency,
            rate_policy=None,
            include_seat_cost=True,
            filters=ReportFilters(),
            sort="key",
        )

    async def drill_facts(
        self,
        session: AsyncSession,
        viewer: User,
        *,
        project: Project | None,
        date_from: date,
        date_to: date,
        filters: ReportFilters,
        dim: str | None,
        keys: Collection[Any] | None = None,
        users: Collection[int] = (),
    ) -> DrillFacts:
        """Who used what in a report's entries: the people, per *dim* value and per person.

        Grouped queries over the same counted entries the report counts: the
        number of people and of days; the number of people per value of *dim*
        (not for ``user``), for the values in *keys* only (the rows a page
        shows; None: every value); and per person in *users* (the people a
        page names) the tools, cost types and plans used
        (:meth:`person_usage`). Each is bounded by what the page shows, never
        by the number of people. Plan ids stay here; the caller decides who
        may see plan names.
        """
        conditions = await self.conditions(session, viewer, project, date_from, date_to, filters)
        facts = DrillFacts()
        source = usage_source(conditions, [AiUsageEntry.user_id, AiUsageEntry.usage_date])
        user, day = source.column(AiUsageEntry.user_id), source.column(AiUsageEntry.usage_date)
        people, days = (
            await session.execute(
                select(func.count(func.distinct(user)), func.count(func.distinct(day)))
                .select_from(source.table)
                .where(*source.conditions)
            )
        ).one()
        facts.people, facts.days = int(people or 0), int(days or 0)
        if dim is not None and dim != "user" and dim in GROUP_BY and (keys is None or keys):
            dim_columns, laterals = await self._dimension_columns(session, viewer, (dim,))
            source = usage_source(conditions, [dim_columns[dim], AiUsageEntry.user_id], laterals)
            column = source.column(dim_columns[dim])
            user = source.column(AiUsageEntry.user_id)
            stmt = _joined(select(column, func.count(func.distinct(user))).select_from(source.table), laterals)
            stmt = stmt.where(*source.conditions).group_by(column)
            if keys is not None:
                values = [k for k in keys if k is not None and k != HIDDEN_ISSUE]
                wanted: ColumnElement[bool] | None = column.in_(values) if values else None
                if None in keys:
                    wanted = column.is_(None) if wanted is None else (wanted | column.is_(None))
                if wanted is None:
                    wanted = false()
                stmt = stmt.where(wanted)
            facts.people_by_key = {key: int(n) for key, n in (await session.execute(stmt)).all()}
        if users:
            facts.usage = await self._person_usage(session, conditions, users)
        return facts

    async def person_usage(
        self,
        session: AsyncSession,
        viewer: User,
        *,
        project: Project | None,
        date_from: date,
        date_to: date,
        filters: ReportFilters,
        users: Collection[int],
    ) -> dict[int, PersonUsage]:
        """Per person in *users*: the tools, cost types and plans their counted entries in the report used."""
        if not users:
            return {}
        conditions = await self.conditions(session, viewer, project, date_from, date_to, filters)
        return await self._person_usage(session, conditions, users)

    @staticmethod
    async def _person_usage(
        session: AsyncSession, conditions: list[Any], users: Collection[int]
    ) -> dict[int, PersonUsage]:
        keys = [AiUsageEntry.user_id, AiUsageEntry.tool_slug, AiUsageEntry.cost_type, AiUsageEntry.subscription_id]
        source = usage_source([*conditions, AiUsageEntry.user_id.in_(list(users))], keys)
        grouped = [source.column(k) for k in keys]
        stmt = (
            select(*grouped)
            .select_from(source.table)
            .where(*source.conditions)
            .group_by(*grouped)
            .order_by(grouped[0], grouped[1])
        )
        out: dict[int, PersonUsage] = {}
        for user_id, tool, cost_type, sub_id in (await session.execute(stmt)).all():
            usage = out.setdefault(user_id, PersonUsage())
            if tool not in usage.tools:
                usage.tools.append(tool)
            usage.cost_types.add(cost_type)
            if sub_id is not None and cost_type == "subscription":
                usage.subscription_ids.add(sub_id)
        return out

    async def sees_every_entry(
        self, session: AsyncSession, viewer: User, project: Project, date_from: date, date_to: date
    ) -> bool:
        """Whether *viewer* reads every counted entry of *project* from *date_from* to *date_to*.

        Administrators do. Anyone else needs ``view_ai_usage`` with visibility
        ``all`` there, and no counted entry of the range may be hidden from
        them (entries on private issues they cannot see). The gate of seat
        cost in project reports.
        """
        from specivo.services.api_key_scope import admin_reaches
        from specivo.services.permission_service import ai_usage_visibility

        if admin_reaches(viewer, project.id):
            return True
        if viewer.is_anonymous or await ai_usage_visibility(session, viewer, project) != AI_USAGE_VISIBILITY_ALL:
            return False
        clause = await self._usage.visible_entries_clause(session, viewer, project)
        if clause is None:
            return True
        hidden = await session.scalar(
            select(
                exists().where(
                    AiUsageEntry.project_id == project.id,
                    AiUsageEntry.usage_date.between(date_from, date_to),
                    AiUsageEntry.excluded_at.is_(None),
                    ~clause,
                )
            )
        )
        return not hidden

    # -- the grouped query ---------------------------------------------------------

    @staticmethod
    async def _grouped_rows(
        session: AsyncSession,
        conditions: list[Any],
        dims: tuple[str, ...],
        dim_columns: dict[str, Any],
        laterals: list[Any],
        *,
        with_accounts: bool = False,
        with_seats: bool = True,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The usage rows and the seat rows: per group x day x currencies with the sums, and the subscription usage
        per group x day x user x plan that seat cost is allocated over.

        The usage rows are grouped by the day (conversion goes by day), cost
        type, payer and the two currencies besides *dims*; the seat rows (only
        with *with_seats*) by the user and subscription too, which allocation
        needs, and hold the ``subscription`` entries with an API-equivalent
        value only. *with_accounts* (the reimbursable measure) adds the
        billing account (``account``) and project (``project_ref``) and reads
        one list at the seat rows' grain for both, so each share and
        reimbursable part is rounded per that group. When the sums come from
        the entries (a condition or dimension the rollup does not hold, or the
        rollup off: :func:`~specivo.services.ai_usage_rollup.rollup_reads`),
        both are that one list too: one scan of the entries, not two. Which of
        the two it is, is settled here from the seat rows' keys before either
        list is read. *dim_columns* holds the
        expression of each of *dims* and *laterals* the joins they need
        (``_dimension_columns``).
        """
        usage_keys: dict[str, Any] = {
            "usage_date": AiUsageEntry.usage_date,
            "cost_type": AiUsageEntry.cost_type,
            "payer": AiUsageEntry.payer,
            "marginal_currency": AiUsageEntry.marginal_currency,
            "api_currency": AiUsageEntry.api_equivalent_currency,
        }
        seat_keys: dict[str, Any] = {
            "usage_date": AiUsageEntry.usage_date,
            "user": AiUsageEntry.user_id,
            "subscription_id": AiUsageEntry.subscription_id,
            **usage_keys,
        }
        if with_accounts:
            seat_keys["account"] = AiUsageEntry.billing_account_id
            seat_keys["project_ref"] = AiUsageEntry.project_id
        for dim in dims:
            usage_keys.setdefault(dim, dim_columns[dim])
            seat_keys.setdefault(dim, dim_columns[dim])
        if with_accounts or not usage_source(conditions, list(seat_keys.values()), laterals).rollup:
            rows = await _group_sums(session, conditions, seat_keys, laterals)
            return rows, rows
        usage = await _group_sums(session, conditions, usage_keys, laterals)
        if not with_seats:
            return usage, []
        subscribed = [
            AiUsageEntry.cost_type == "subscription",
            AiUsageEntry.subscription_id.is_not(None),
            AiUsageEntry.api_equivalent_currency.is_not(None),
        ]
        return usage, await _group_sums(session, [*conditions, *subscribed], seat_keys, laterals)

    @staticmethod
    async def _visible_issues(session: AsyncSession, viewer: User, issue_ids: set[int]) -> set[int]:
        from specivo.services.issue_service import IssueService

        if not issue_ids:
            return set()
        stmt = select(Issue.id).where(id_in(Issue.id, issue_ids))
        clause = await IssueService().visible_issues_clause(session, viewer)
        if clause is not None:
            stmt = stmt.where(clause)
        return set((await session.execute(stmt)).scalars().all())

    # -- seat allocation -------------------------------------------------------------

    async def _seat_items(  # noqa: C901, PLR0912, PLR0915
        self,
        session: AsyncSession,
        builder: _RowBuilder,
        raw: list[dict[str, Any]],
        *,
        date_from: date,
        date_to: date,
        user_id: int | None,
        unallocated: bool,
    ) -> list[_SeatItem]:
        """The seat cost shares, each on its row and its payer's total, in the plan's currency.

        A fee is carried per plan, person and month: a personal plan's holder
        carries all of it, each member of a company seat plan one seat
        (:func:`specivo.core.ai_subscriptions.prorated_fee` with ``seats``), and
        a company plan's vacant seats are unallocated and nobody's.
        """
        from specivo.services.ai_subscription_service import AiSubscriptionService

        first, last = month_first(date_from.year, date_from.month), month_last(date_to.year, date_to.month)
        stmt = select(AiSubscription).where(
            AiSubscription.starts_on <= last,
            (AiSubscription.ends_on.is_(None)) | (AiSubscription.ends_on >= first),
        )
        if unallocated:
            if user_id is not None:
                held = select(AiSubscriptionMember.subscription_id).where(AiSubscriptionMember.user_id == user_id)
                stmt = stmt.where(
                    (AiSubscription.user_id == user_id)
                    | (AiSubscription.user_id.is_(None) & AiSubscription.id.in_(held))
                )
        else:
            used = {r["subscription_id"] for r in raw if r["subscription_id"] is not None}
            if not used:
                return []
            stmt = stmt.where(AiSubscription.id.in_(used))
        subscriptions = {s.id: s for s in (await session.execute(stmt)).scalars().all()}
        if not subscriptions:
            return []
        payers, recoverable = await seat_account_terms(session, subscriptions, unallocated=unallocated)
        members = await AiSubscriptionService().members_of(
            session, (s.id for s in subscriptions.values() if s.user_id is None)
        )

        def shares(
            sub: AiSubscription, year: int, month: int, lo: date | None = None, hi: date | None = None
        ) -> dict[int | None, Decimal]:
            """The fee of *sub* in a month per person who carries it (narrowed to *lo*-*hi* when given)."""
            if sub.user_id is not None:
                fee, days = prorated_fee(
                    sub.amount, sub.billing_period, sub.starts_on, sub.ends_on, year, month, first=lo, last=hi
                )
                return {sub.user_id: fee} if days else {}
            out: dict[int | None, Decimal] = {}
            seats = sub.seat_count or 1
            for member in members.get(sub.id, []):
                span = member_span(sub, member)
                if span is None:
                    continue
                fee, days = prorated_fee(
                    sub.amount, sub.billing_period, span[0], span[1], year, month, first=lo, last=hi, seats=seats
                )
                if days:
                    out[member.user_id] = out.get(member.user_id, Decimal(0)) + fee
            return out

        months = list(months_between(date_from, date_to))
        # The month's whole fee share, per plan, person carrying it and month.
        fees: dict[tuple[int, int | None, int, int], Decimal] = {}
        for sub in subscriptions.values():
            for year, month in months:
                for holder_id, fee in shares(sub, year, month).items():
                    fees[(sub.id, holder_id, year, month)] = fee

        weights, factors = await self._weights(session, subscriptions, first, last)
        today = utcnow().date()
        items: list[_SeatItem] = []

        def rate_day(year: int, month: int) -> date:
            return min(month_last(year, month), today) if SEAT_RATE_DAY == "month_end" else month_first(year, month)

        # Allocated shares, on the rows of the entries that carry them.
        for r in raw:
            sub_id = r["subscription_id"]
            if r["cost_type"] != "subscription" or sub_id is None or r["api"] is None or r["api_currency"] is None:
                continue
            plan = subscriptions.get(sub_id)
            day: date = r["usage_date"]
            key = (sub_id, r["user"], day.year, day.month)
            if plan is None or key not in fees:
                continue
            total = weights.get(key)
            factor = factors.get((r["api_currency"], plan.currency_code, day))
            if not total or factor is None:
                continue
            weight = r["api"] * factor
            share = (fees[key] * weight / total).quantize(_SHARE_EXPONENT, rounding=ROUND_HALF_UP)
            items.append(
                _SeatItem(
                    rows=(builder.row_for(r), builder.payer_row(r["payer"])),
                    money=Money(share, plan.currency_code),
                    day=rate_day(day.year, day.month),
                    allocated=True,
                    reimburse=r.get("reimburse"),
                    recoverable_fraction=recoverable.get(sub_id, Decimal(0)),
                )
            )

        # Fees no entry carries: a person's month without usage of the plan, and a company plan's vacant seats.
        if unallocated:

            def unallocated_item(
                sub: AiSubscription, holder_id: int | None, part: Decimal, year: int, month: int
            ) -> _SeatItem:
                day = max(month_first(year, month), date_from, sub.starts_on)
                payer = payers.get(sub.billing_account_id, PAYER_UNKNOWN) if sub.billing_account_id else PAYER_UNKNOWN
                row = builder.seat_row(
                    user_id=holder_id,
                    provider=sub.provider,
                    subscription_id=sub.id,
                    day=day,
                    payer=payer,
                    billing_account=sub.billing_account_id,
                )
                amount = Money(part.quantize(_SHARE_EXPONENT, rounding=ROUND_HALF_UP), sub.currency_code)
                return _SeatItem(
                    rows=(row, builder.payer_row(payer)),
                    money=amount,
                    day=rate_day(year, month),
                    allocated=False,
                    recoverable_fraction=recoverable.get(sub.id, Decimal(0)),
                )

            for sub in sorted(subscriptions.values(), key=lambda s: s.id):
                for year, month in months:
                    narrowed = shares(sub, year, month, date_from, date_to)
                    for holder_id, part in sorted(narrowed.items(), key=lambda kv: kv[0] or 0):
                        if user_id is not None and holder_id != user_id:
                            continue
                        if weights.get((sub.id, holder_id, year, month)) or not part:
                            continue
                        items.append(unallocated_item(sub, holder_id, part, year, month))
                    if sub.user_id is None and user_id is None:
                        vacant = sum(
                            (
                                c.amount.amount
                                for c in vacant_charges(
                                    sub,
                                    sub.seat_count or 1,
                                    members.get(sub.id, []),
                                    max(month_first(year, month), date_from),
                                    min(month_last(year, month), date_to),
                                )
                            ),
                            Decimal(0),
                        )
                        if vacant:
                            items.append(unallocated_item(sub, None, vacant, year, month))
        return items

    async def _weights(
        self,
        session: AsyncSession,
        subscriptions: dict[int, AiSubscription],
        first: date,
        last: date,
    ) -> tuple[dict[tuple[int, int | None, int, int], Decimal], dict[tuple[str, str, date], Decimal]]:
        """Allocation weights per plan, person and month, and the factors converting values into plan currencies.

        Every counted ``subscription`` entry linked to the plans, whoever may
        see it. A value that cannot be converted into the plan's currency
        weighs nothing, like an unpriced entry. Returns ``(weights, factors)``
        where ``factors[(from, to, day)]`` is the effective rate.
        """
        from specivo.services.exchange_rate_service import ExchangeRateService

        values = await _subscription_values(session, list(subscriptions), first, last)
        factors: dict[tuple[str, str, date], Decimal] = {}
        # Values in another currency than their plan's, converted once per plan currency at the entry date.
        foreign: dict[str, list[tuple[Money, date]]] = defaultdict(list)
        for sid, _uid, day, code, amount in values:
            target = subscriptions[sid].currency_code
            if code == target:
                factors[(code, target, day)] = Decimal(1)
            else:
                foreign[target].append((Money(amount, code), day))
        rates = ExchangeRateService()
        # A weight is converted at the rate of its own day, whatever policy the report uses.
        for target, items in foreign.items():
            for result in await rates.convert_many(session, items, target):
                if isinstance(result, Converted):
                    factors[(result.original.currency, target, result.on)] = result.rate.rate
        weights: dict[tuple[int, int | None, int, int], Decimal] = defaultdict(Decimal)
        for sid, uid, day, code, amount in values:
            factor = factors.get((code, subscriptions[sid].currency_code, day))
            if factor is not None:
                weights[(sid, uid, day.year, day.month)] += amount * factor
        return dict(weights), factors

    # -- conversion and labels ---------------------------------------------------------

    @staticmethod
    async def _convert(
        session: AsyncSession,
        rates: Any,
        builder: _RowBuilder,
        seat_items: list[_SeatItem],
        target: str,
        policy: RatePolicy,
        *,
        gross_seats: bool = False,
    ) -> None:
        """Convert every amount in one batch (two queries) and file the results on their rows.

        A seat share is converted once and filed on its row and its payer's
        total; its reimbursable part (share x the account's factor) is an
        amount of its own.
        """
        targets: list[list[tuple[ReportRow, str]]] = []
        items: list[tuple[Money, date]] = []
        for row, measure, money, day in builder.amounts():
            targets.append([(row, measure)])
            items.append((money, day))
        for item in seat_items:
            measure = "seat_allocated" if item.allocated else "seat_unallocated"
            targets.append([(row, measure) for row in item.rows])
            items.append((item.money if gross_seats else item.net_money(), item.day))
            if item.reimburse:
                part = (item.money.amount * item.reimburse).quantize(_SHARE_EXPONENT, rounding=ROUND_HALF_UP)
                targets.append([(row, "reimbursable") for row in item.rows])
                items.append((Money(part, item.money.currency), item.day))
        if not items:
            return
        results = await rates.convert_many(session, items, target, policy)
        for filed, result in zip(targets, results, strict=True):
            for row, measure in filed:
                row._results[measure].append(result)

    @staticmethod
    async def _label(  # noqa: C901, PLR0912
        session: AsyncSession, viewer: User, project: Project | None, rows: list[ReportRow], dims: tuple[str, ...]
    ) -> None:
        """Fill ``labels``: user names, project keys, issue keys, tool names, releases, sprints and billing
        accounts (one query each); a billing account *viewer* may not see is "Personal account"."""
        from specivo.services.ai_subscription_service import AiToolService

        user_ids = {r.key.get("user") for r in rows if r.key.get("user") is not None}
        project_ids = {r.key.get("project") for r in rows if r.key.get("project") is not None}
        issue_ids = {r.key.get("issue") for r in rows if r.key.get("issue")}
        users: dict[int, str] = {}
        if "user" in dims and user_ids:
            for u in (await session.execute(select(User).where(id_in(User.id, user_ids)))).scalars():
                users[u.id] = u.display_name or u.login
        projects: dict[int, str] = {}
        if "project" in dims and project_ids:
            stmt = select(Project.id, Project.key).where(id_in(Project.id, project_ids))
            projects = {pid: key for pid, key in (await session.execute(stmt)).all()}
        issues: dict[int, str] = {}
        if "issue" in dims and issue_ids:
            stmt_i = select(Issue.id, Issue.project_key, Issue.sequence_number).where(id_in(Issue.id, issue_ids))
            issues = {iid: f"{key}-{n}" for iid, key, n in (await session.execute(stmt_i)).all()}
        tools: dict[str, str] = {}
        if "tool" in dims:
            tools = {t.slug: t.name for t in await AiToolService().list_tools(session, active_only=False)}
        planned = {
            dim: await planning_labels(session, dim, {r.key.get(dim) for r in rows} - {None}, project)
            for dim in dims
            if dim in PLANNING_DIMENSIONS
        }
        accounts: dict[int, str | None] = {}
        if "billing_account" in dims:
            accounts = await account_names(session, viewer, {r.key.get("billing_account") for r in rows})
        for row in rows:
            for dim in dims:
                value = row.key.get(dim)
                if value is None:
                    row.labels[dim] = ""
                elif dim == "user":
                    row.labels[dim] = users.get(value, str(value))
                elif dim == "project":
                    row.labels[dim] = projects.get(value, "")
                elif dim == "issue":
                    row.labels[dim] = issues.get(value, "") if value != HIDDEN_ISSUE else ""
                elif dim == "tool":
                    row.labels[dim] = tools.get(value, value)
                elif dim == "attended":
                    row.labels[dim] = ATTENDED_LABELS[bool(value)]
                elif dim == "payer":
                    row.labels[dim] = PAYER_LABELS.get(value, str(value))
                elif dim == "billing_account":
                    row.labels[dim] = accounts.get(value) or PERSONAL_ACCOUNT_LABEL
                elif dim in planned:
                    row.labels[dim] = planned[dim].get(value, "")
                else:
                    row.labels[dim] = str(value)


# ---------------------------------------------------------------------------
# Building rows
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _SeatItem:
    """A seat cost share in its plan's currency: the rows it is filed on (its row, its payer's total),
    the day it is converted at, and the reimbursable factor of the entries carrying it."""

    rows: tuple[ReportRow, ...]
    money: Money
    day: date
    allocated: bool
    reimburse: Decimal | None = None
    recoverable_fraction: Decimal = Decimal(0)

    def net_money(self) -> Money:
        if not self.recoverable_fraction:
            return self.money
        net = (self.money.amount * (1 - self.recoverable_fraction)).quantize(_SHARE_EXPONENT, rounding=ROUND_HALF_UP)
        return Money(net, self.money.currency)


class _RowBuilder:
    """Folds the grouped query rows into report rows and the payer totals, and collects the amounts to convert."""

    def __init__(self, dims: tuple[str, ...], period: str | None) -> None:
        self.dims = dims
        self.period = period
        self._rows: dict[tuple[Any, ...], ReportRow] = {}
        # The totals per payer, keyed ("payer", payer): filed beside the rows, never one of them.
        self._payers: dict[tuple[Any, ...], ReportRow] = {}
        # Per row and measure: (currency, day) -> sum, so each day and currency is converted once.
        self._amounts: dict[tuple[Any, ...], dict[str, dict[tuple[str, date], Decimal]]] = {}
        self._seat_only = any(d not in _SEAT_DIMENSIONS for d in dims)
        #: The issues and billing accounts the viewer may see (others fold into one hidden key each);
        #: None without a viewer, where nothing is folded.
        self.visible_issues: set[int] | None = None
        self.visible_accounts: set[int] | None = None

    def _get(self, key_values: dict[str, Any], day: date, seat_only: bool = False) -> tuple[tuple[Any, ...], ReportRow]:
        start = period_start(day, self.period)
        key = (seat_only, start, *[key_values.get(d) for d in self.dims])
        row = self._rows.get(key)
        if row is None:
            row = ReportRow(key={d: key_values.get(d) for d in self.dims}, period=start, seat_only=seat_only)
            self._rows[key] = row
            self._amounts[key] = {"marginal": defaultdict(Decimal), "api_equivalent": defaultdict(Decimal)}
        return key, row

    def row_for(self, raw: dict[str, Any]) -> ReportRow:
        return self._get(raw, raw["usage_date"])[1]

    def _payer(self, payer: str | None) -> tuple[tuple[Any, ...], ReportRow]:
        value = payer or PAYER_UNKNOWN
        key = ("payer", value)
        row = self._payers.get(key)
        if row is None:
            row = ReportRow(key={"payer": value}, period=None, labels={"payer": PAYER_LABELS.get(value, value)})
            self._payers[key] = row
            self._amounts[key] = {"marginal": defaultdict(Decimal), "api_equivalent": defaultdict(Decimal)}
        return key, row

    def payer_row(self, payer: str | None) -> ReportRow:
        """The total row of *payer* (``unknown`` for none)."""
        return self._payer(payer)[1]

    def payer_rows(self) -> list[ReportRow]:
        """The payer totals in :data:`ENTRY_PAYERS` order."""
        order = {p: i for i, p in enumerate(ENTRY_PAYERS)}
        return sorted(self._payers.values(), key=lambda r: order.get(r.key["payer"], len(order)))

    def add_usage(self, raw: dict[str, Any]) -> None:
        self._add(*self._get(raw, raw["usage_date"]), raw)
        self._add(*self._payer(raw.get("payer")), raw)

    def _add(self, key: tuple[Any, ...], row: ReportRow, raw: dict[str, Any]) -> None:
        row.entries += raw["entries"]
        row.unpriced_entries += raw["unpriced"]
        row.request_count += raw["requests"]
        for c, n in raw["tokens"].items():
            row.tokens[c] += n
        day = raw["usage_date"]
        if raw["marginal"] is not None and raw["marginal_currency"]:
            self._amounts[key]["marginal"][(raw["marginal_currency"], day)] += raw["marginal"]
            factor = raw.get("reimburse")
            if factor:
                part = (raw["marginal"] * factor).quantize(_SHARE_EXPONENT, rounding=ROUND_HALF_UP)
                self._amounts[key].setdefault("reimbursable", defaultdict(Decimal))
                self._amounts[key]["reimbursable"][(raw["marginal_currency"], day)] += part
        if raw["api"] is not None and raw["api_currency"]:
            self._amounts[key]["api_equivalent"][(raw["api_currency"], day)] += raw["api"]
            if raw["cost_type"] == "subscription":
                self._amounts[key].setdefault("seat_api", defaultdict(Decimal))
                self._amounts[key]["seat_api"][(raw["api_currency"], day)] += raw["api"]

    def seat_row(
        self,
        *,
        user_id: int | None,
        provider: str,
        subscription_id: int,
        day: date,
        payer: str | None = None,
        billing_account: int | None = None,
    ) -> ReportRow:
        values = {
            "user": user_id,
            "provider": provider,
            "cost_type": "subscription",
            "subscription": subscription_id,
            "payer": payer,
            "billing_account": billing_account,
        }
        return self._get(values, day, seat_only=self._seat_only)[1]

    def amounts(self) -> Iterable[tuple[ReportRow, str, Money, date]]:
        for key, measures in self._amounts.items():
            row = self._rows[key] if key in self._rows else self._payers[key]
            for measure, sums in measures.items():
                for (code, day), amount in sorted(sums.items()):
                    yield row, measure, Money(amount, code), day

    def rows(self) -> list[ReportRow]:
        return list(self._rows.values())


def _fold_hidden(
    rows: Iterable[dict[str, Any]], dims: tuple[str, ...], visible_issues: set[int], names: dict[int, str | None]
) -> None:
    """Fold the issues and billing accounts the viewer cannot see in *rows* into one hidden key each."""
    for r in rows:
        if "issue" in dims and r["issue"] is not None and r["issue"] not in visible_issues:
            r["issue"] = HIDDEN_ISSUE
        account = r["billing_account"]
        if "billing_account" in dims and account is not None and names.get(account) is None:
            r["billing_account"] = HIDDEN_ACCOUNT


async def _group_sums(
    session: AsyncSession, conditions: list[Any], keys: dict[str, Any], laterals: list[Any]
) -> list[dict[str, Any]]:
    """:func:`grouped_sums` with every grouping dimension and internal key present (None when not grouped)."""
    out = await grouped_sums(session, conditions, keys, laterals)
    for item in out:
        for name in (*GROUP_BY, "user", "subscription_id", "account", "project_ref"):
            item.setdefault(name, None)
    return out


async def _subscription_values(
    session: AsyncSession, subscription_ids: list[int], first: date, last: date
) -> list[tuple[int, int, date, str, Decimal]]:
    """The API-equivalent value of the counted entries of *subscription_ids*, per plan, person, day and currency."""
    keys = [
        AiUsageEntry.subscription_id,
        AiUsageEntry.user_id,
        AiUsageEntry.usage_date,
        AiUsageEntry.api_equivalent_currency,
    ]
    # The amount and its currency are set together: a currency means a value.
    source = usage_source(
        [
            AiUsageEntry.subscription_id.in_(subscription_ids),
            AiUsageEntry.cost_type == "subscription",
            AiUsageEntry.excluded_at.is_(None),
            AiUsageEntry.api_equivalent_currency.is_not(None),
            AiUsageEntry.usage_date.between(first, last),
        ],
        keys,
    )
    grouped = [source.column(k) for k in keys]
    stmt: Any = select(*grouped, source.api()).select_from(source.table)
    stmt = stmt.where(*source.conditions).group_by(*grouped)
    return [
        (sid, uid, day, str(code), amount)
        for sid, uid, day, code, amount in (await session.execute(stmt)).all()
        if sid is not None and amount is not None
    ]


def _joined(stmt: Any, laterals: list[Any]) -> Any:
    """*stmt* (selecting from the entries) with each lateral of ``_dimension_columns`` left-joined."""
    for lateral in laterals:
        stmt = stmt.outerjoin(lateral, true())
    return stmt


def fold_rows(rows: list[ReportRow], currency: str, seat_shown: bool, reimbursable_shown: bool = False) -> ReportRow:
    """One row summing *rows* (an "other" group of a long report), finished like any row."""
    row = _totals_row(rows)
    _finish(row, currency, seat_shown, reimbursable_shown)
    return row


def _period_column(period: str) -> Any:
    """The first day of an entry's *period* bucket in SQL (as :func:`period_start`: ISO weeks start on Monday)."""
    if period == "day":
        return AiUsageEntry.usage_date
    # A timestamp without zone, so the bucket never depends on the session time zone.
    return cast(func.date_trunc(period, cast(AiUsageEntry.usage_date, TIMESTAMP())), Date)


def _time_group_column(dim: str, column: Any, builder: _RowBuilder) -> Any:
    """*dim*'s group expression for the agent time, folding what the viewer cannot see as the rows do."""
    folded = {
        "issue": (builder.visible_issues, HIDDEN_ISSUE),
        "billing_account": (builder.visible_accounts, HIDDEN_ACCOUNT),
    }
    if dim not in folded:
        return column
    visible, hidden = folded[dim]
    if visible is None:
        return column
    # One array parameter, whatever the number of visible ids.
    seen = any_(bindparam(None, sorted(visible), type_=ARRAY(BigInteger)))
    return case((column == seen, column), (column.is_not(None), literal(hidden)), else_=None)


def _totals_row(rows: list[ReportRow]) -> ReportRow:
    """Rows added up. Agent time: summed seconds and measured entries add; the wall clock does not (None)."""
    total = ReportRow(key={}, period=None, wall_seconds=None)
    for row in rows:
        total.entries += row.entries
        total.active_seconds += row.active_seconds
        total.measured_entries += row.measured_entries
        total.unpriced_entries += row.unpriced_entries
        total.request_count += row.request_count
        for c, n in row.tokens.items():
            total.tokens[c] += n
        for measure, results in row._results.items():
            total._results[measure].extend(results)
    return total


def _finish(row: ReportRow, currency: str, seat_shown: bool, reimbursable_shown: bool = False) -> None:
    """Fold the row's conversion results into summaries, total spend, leverage and the reimbursable amount."""
    res = row._results
    if reimbursable_shown:
        row.reimbursable = summarize(res.get("reimbursable", []), currency)
    row.marginal = summarize(res.get("marginal", []), currency)
    row.api_equivalent = summarize(res.get("api_equivalent", []), currency)
    if seat_shown:
        row.seat_allocated = summarize(res.get("seat_allocated", []), currency)
        row.seat_unallocated = summarize(res.get("seat_unallocated", []), currency)
        seats = [*res.get("seat_allocated", []), *res.get("seat_unallocated", [])]
        row.total_spend = summarize([*res.get("marginal", []), *seats], currency)
        seat_total = summarize(seats, currency).total
        row.seat_api = summarize(res.get("seat_api", []), currency)
        if seat_total.amount > 0:
            covered = row.seat_api.total
            row.leverage = (covered.amount / seat_total.amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    else:
        row.total_spend = row.marginal


def _sort_key(dims: tuple[str, ...], period: str | None, sort: str) -> Any:  # noqa: ARG001
    def key(row: ReportRow) -> tuple[Any, ...]:
        parts: list[Any] = []
        if sort == "spend":
            spend = row.total_spend.total.amount if row.total_spend is not None else Decimal(0)
            parts.append(-spend)
        parts.append(row.period or date.min)
        parts.append(row.seat_only)
        for dim in dims:
            label = row.labels.get(dim, "")
            # Empty values ("no project", "no branch") last.
            parts.append((label == "", label.lower()))
        return tuple(parts)

    return key


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------

CSV_TOKEN_COLUMNS = tuple(f"tokens_{c}" for c in TOKEN_CLASSES)


def _amount(summary: ConversionSummary | None) -> str:
    if summary is None:
        return ""
    return format_decimal_plain(summary.total.quantize().amount)


def _unconverted(name: str, summary: ConversionSummary | None) -> str:
    if summary is None:
        return ""
    return "; ".join(
        f"{name}: {format_decimal_plain(g.amount.quantize().amount)} {g.currency} ({g.reason})"
        for g in summary.unconverted
    )


def report_csv(report: SpendReport) -> str:
    """The report as CSV: one line per row, a ``total`` line, then one ``total:<payer>`` line per payer
    (when some usage has a known payer).

    Amounts are in the reporting currency; ``reimbursable`` is a column only
    where the report shows it. ``agent_hours`` (summed agent time) and
    ``wall_hours`` (wall clock) are decimal hours with two places, empty when
    nothing in the row is measured; the ``total`` line's wall clock is the
    union over every entry, so it is not the sum of the column.

    Values a formula could start with are quoted with a leading apostrophe
    (labels come from people: branch and model names).
    """
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    seat = report.seat_cost_shown
    header = ["period", *[f"{d}" for d in report.group_by], "entries", "requests", *CSV_TOKEN_COLUMNS]
    header += ["currency", "marginal_spend", "api_equivalent_value"]
    if seat:
        header += ["allocated_seat_cost", "unallocated_seat_cost", "total_spend", "leverage"]
    if report.reimbursable_shown:
        header += ["reimbursable"]
    header += ["unpriced_entries", "not_converted", "agent_hours", "wall_hours"]
    writer.writerow(header)

    def line(row: ReportRow, label: str | None) -> list[str]:
        cells = [row.period.isoformat() if row.period else (label or "")]
        for dim in report.group_by:
            value = row.labels.get(dim, "")
            if dim == "issue" and row.key.get("issue") == HIDDEN_ISSUE:
                value = "(hidden)"
            elif row.seat_only and row.key.get(dim) is None:
                value = "(unallocated seat)"
            cells.append(_safe(value))
        cells += [str(row.entries), str(row.request_count), *[str(row.tokens[c]) for c in TOKEN_CLASSES]]
        cells += [report.currency, _amount(row.marginal), _amount(row.api_equivalent)]
        if seat:
            cells += [
                _amount(row.seat_allocated),
                _amount(row.seat_unallocated),
                _amount(row.total_spend),
                format_decimal_plain(row.leverage) if row.leverage is not None else "",
            ]
        if report.reimbursable_shown:
            cells.append(_amount(row.reimbursable))
        notes = "; ".join(
            n
            for n in (
                _unconverted("marginal_spend", row.marginal),
                _unconverted("api_equivalent_value", row.api_equivalent),
                _unconverted("allocated_seat_cost", row.seat_allocated) if seat else "",
                _unconverted("unallocated_seat_cost", row.seat_unallocated) if seat else "",
                _unconverted("reimbursable", row.reimbursable) if report.reimbursable_shown else "",
            )
            if n
        )
        cells += [str(row.unpriced_entries), notes, _hours_cell(row.agent_hours), _hours_cell(row.wall_hours)]
        return cells

    for row in report.rows:
        writer.writerow(line(row, None))
    writer.writerow(line(report.totals, "total"))
    # Per-payer lines only when something says who paid: a report of unattributed usage keeps its shape.
    known = any(r.key["payer"] != PAYER_UNKNOWN for r in report.payer_totals)
    for payer_row in report.payer_totals if known else []:
        cells = line(payer_row, f"total:{payer_row.key['payer']}")
        # A payer total has no grouping values.
        for i in range(len(report.group_by)):
            cells[1 + i] = ""
        writer.writerow(cells)
    return buf.getvalue()


def _hours_cell(hours: Decimal | None) -> str:
    return format_decimal_plain(hours) if hours is not None else ""


def _safe(value: str) -> str:
    """Neutralise spreadsheet formulas in a cell (``=``, ``+``, ``-``, ``@`` and control starts)."""
    if value and value[0] in "=+-@\t\r":
        return "'" + value
    return value


def default_range(preset: str | None, today: date | None = None) -> tuple[date, date]:
    """``(first, last)`` of a period preset: ``7d``, ``30d`` (default), ``this_month``, ``last_month``."""
    today = today or utcnow().date()
    if preset == "7d":
        return today - timedelta(days=6), today
    if preset == "this_month":
        return today.replace(day=1), today
    if preset == "last_month":
        last = today.replace(day=1) - timedelta(days=1)
        return last.replace(day=1), last
    return today - timedelta(days=29), today


PRESETS: tuple[str, ...] = ("7d", "30d", "this_month", "last_month", "custom")


def normalize_filter_provider(value: str | None) -> str | None:
    if not value or not value.strip():
        return None
    return normalize_provider(value) or value.strip().lower()


__all__ = [
    "GROUP_BY",
    "HIDDEN_ISSUE",
    "PERIODS",
    "PRESETS",
    "SEAT_RATE_DAY",
    "SORTS",
    "AiSpendReportService",
    "DrillFacts",
    "PersonUsage",
    "PolicyKind",
    "ReportFilters",
    "ReportRow",
    "SpendReport",
    "default_range",
    "fold_rows",
    "parse_group_by",
    "period_end",
    "period_start",
    "report_csv",
]
