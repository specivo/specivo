"""AI usage entries: who may read and write them, their costs and the range recompute.

The sibling of ``TimeEntryService``, with a reporter and an "on behalf of" user.

Reading
-------
``visible_entries_clause`` (one project) and ``visible_entries_clause_any``
(across projects) decide which entries a user reads; every reader goes
through one of them. An entry is visible when any of these holds:

1. it is logged in the reader's name (``user_id``): always, without
   ``view_ai_usage``, unassigned or not, and whatever issue it is on;
2. the reader reported it (``reporter_user_id``): a service account sees what
   it wrote;
3. the reader's roles in its project grant ``view_ai_usage`` with
   ``ai_usage_visibility = 'all'`` (``'own'`` adds nothing beyond rule 1);
4. the reader is an administrator.

Rules 2 and 3 hide entries on issues the reader cannot see. Unassigned
entries (no project) of others are visible to administrators and to their
reporter only. A project-limited API key narrows everything to its projects,
and sees unassigned entries only where it is the reporting key.

Writing
-------
``require_can_log`` decides who may log in whose name:

- for oneself: ``log_ai_usage`` in the project, or no project (unassigned);
- for another user (on behalf): ``log_ai_usage_for_others`` in the project,
  and the target must be an active member there; unassigned entries for
  another user are for administrators only;
- an agent working for a person: also what that person could log
  (``ai_usage_write_guard.ai_usage_log``), the reporter ingest included.

``can_edit``: the entry's user, ``manage_ai_usage`` in its project, or an
administrator; an agent working for a person also needs what that person
would need (``ai_usage_write_guard.ai_usage_edit``, ``ai_usage_move``). Reporter
and import entries keep their token, model and tool columns: only the
project, the issue, the comments and the billing override change. People
exclude them (``excluded_at``) rather than delete them, and a later upsert keeps the
exclusion; administrators may hard-delete. Moving an entry to another project
is checked like logging it there in its user's name (``require_can_log``),
and a move (a changed project or issue) sets ``attribution_method`` to
``manual``, which a reporter's replay never changes again. A replay of an
existing bucket is authorized against the stored entry, never the project
the record names (``_replace``).

Costs
-----
Computed by the server from the tokens and the price table at write time
(:mod:`specivo.core.ai_usage`), and stored as a snapshot with ``price_id`` and
``priced_at``. A client-reported cost is stored apart (``reported_cost``) and
used as the marginal cost of ``api`` usage only. Prices added or edited later
never change an entry by themselves: :meth:`AiUsageService.recompute_range`
does, each entry at its own ``priced_at``.

Billing
-------
Every write resolves the entry's billing account, payer and cost type
(:mod:`specivo.services.ai_billing_resolution`), keeping the cost type the
record asked for (``requested_cost_type``) and the step that decided
(``billing_method``). A change to a billing account resolves the entries it
may affect again and re-prices those whose cost type or subscription changed
(:meth:`AiUsageService.rebill_for_account`); a moved entry is resolved again
in its new project.

Whoever may edit an entry may also override its billing
(:class:`BillingOverride`, the change key :data:`BILLING_OVERRIDE`): a billing
account the entry's user may use (their own or an instance account, and one
the editor may see; named by id or by slug), whose payer becomes the entry's, or a payer without an
account. The entry's ``billing_method`` becomes ``manual``, which replays and
re-resolution keep (only the cost type follows the account's default);
clearing the override resolves the entry again by the other rules. Every
change of an override is audited (``ai_usage_billing_overridden``).

Measured active time
--------------------
Only reporter records carry it (``AiUsageInput.active_time``); other sources
refuse it. An upsert writes the three columns with the totals, compares them
when deciding ``unchanged``, and clears them when a record for the bucket
comes without them.

Audit: logging for another user, an edit by someone other than the entry's
user, a billing override, excluding and including, deleting, and recomputing
costs.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, and_, exists, false, func, literal, or_, select
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from specivo.core.ai_billing import (
    ACCOUNT_PAYERS,
    BILLING_METHOD_MANUAL,
    BILLING_METHOD_NONE,
    BILLING_METHOD_PROJECT_DEFAULT,
    BILLING_METHOD_RECORD,
    PAYER_UNKNOWN,
    normalize_account_slug,
    normalize_route,
)
from specivo.core.ai_pricing import TOKEN_CLASSES, TokenCounts, model_name_variants, normalize_provider
from specivo.core.ai_usage import (
    COMMENTS_MAX_LENGTH,
    CONTEXT_MAX_LENGTHS,
    EARLIEST_USAGE_DATE,
    FUTURE_TOLERANCE,
    IDEMPOTENCY_KEY_MAX_LENGTH,
    MAX_REQUEST_COUNT,
    CostInputs,
    check_bucket_totals,
    check_tokens,
    compute_costs,
    priced_at_for,
    token_counts,
    utc_midnight,
)
from specivo.core.ai_usage_ingest import ActiveTime
from specivo.core.constants import MAX_HIERARCHY_DEPTH
from specivo.core.exceptions import AppError, NotFoundError, PermissionDeniedError, ValidationError
from specivo.core.money import Money, MoneyError, format_decimal_plain
from specivo.core.sql_ids import id_in
from specivo.core.utils import utcnow
from specivo.models.ai_billing_account import AiBillingAccount
from specivo.models.ai_model_price import AiModelPrice
from specivo.models.ai_subscription import AiSubscription
from specivo.models.ai_usage_entry import (
    AI_USAGE_ATTRIBUTION_METHODS,
    AI_USAGE_COST_TYPES,
    AI_USAGE_SOURCES,
    LOCKED_SOURCES,
    MANUAL_ATTRIBUTION,
    AiUsageEntry,
)
from specivo.models.currency import Currency
from specivo.models.issue import Issue
from specivo.models.member import Member
from specivo.models.project import Project
from specivo.models.role import AI_USAGE_VISIBILITY_ALL
from specivo.models.user import User
from specivo.services import ai_usage_write_guard
from specivo.services.agent_work_session_rebuilds import queue_rebuild
from specivo.services.ai_billing_account_service import AiBillingAccountService
from specivo.services.ai_billing_resolution import (
    BillingLookups,
    BillingRequest,
    BillingResolution,
    BillingResolver,
)
from specivo.services.ai_model_price_service import (
    AiModelPriceService,
    PriceReference,
    model_name_for,
    register_price_reference,
)
from specivo.services.ai_spend_planning import PlanningFilter, planning_conditions, planning_visibility
from specivo.services.api_key_scope import (
    acts_as_admin,
    admin_reaches,
    is_global_admin,
    is_limited_key,
    limited_key_id,
    project_in_scope,
    scope_clause,
)
from specivo.services.issue_module_clause import module_off_projects
from specivo.services.security_audit_service import AuditEvent, SecurityAuditService

if TYPE_CHECKING:
    from fastapi import Request

    from specivo.services.ai_spend_billing import BillingFilter

logger = logging.getLogger(__name__)

#: ``ai_usage_entries.price_id`` / ``priced_at`` point at prices: referenced
#: price rows cannot be deleted, nor ended before the entries priced with them.
PRICE_REFERENCE = PriceReference(table="ai_usage_entries")
register_price_reference(PRICE_REFERENCE)

_audit = SecurityAuditService()
_prices = AiModelPriceService()
_billing_resolver = BillingResolver()

#: Fields a person may change on any entry they may edit.
ATTRIBUTION_FIELDS: frozenset[str] = frozenset({"project_id", "issue_id", "comments"})
#: Fields a person may also change on manual, API and MCP entries.
USAGE_FIELDS: frozenset[str] = frozenset(
    {
        "tool",
        "provider",
        "model",
        "usage_date",
        "started_at",
        "ended_at",
        "request_count",
        "tokens",
        "long_context",
        "cost_type",
        "reported_cost",
        "external_session_id",
        "git_branch",
        "repo_hint",
    }
)
#: The change key of a billing override: a :class:`BillingOverride` sets one, ``None`` clears it.
BILLING_OVERRIDE = "billing"
#: Entry state a billing override changes (and its audit event records).
_BILLING_STATE: tuple[str, ...] = ("billing_method", "billing_account_id", "payer", "cost_type")
#: Usage fields whose change re-prices the entry.
_COST_FIELDS: frozenset[str] = frozenset(
    {"tool", "provider", "model", "usage_date", "started_at", "tokens", "long_context", "cost_type", "reported_cost"}
)

_KEY_RE = re.compile(r"^[\x21-\x7e]+$")
#: Idempotency keys of the usage Specivo itself records (``record_system_usage``); refused on every other path,
#: so nobody can overwrite or pre-create such a bucket.
SYSTEM_KEY_PREFIX = "specivo-system:"


def _refuse_system_key(key: str | None) -> None:
    if (key or "").strip().lower().startswith(SYSTEM_KEY_PREFIX):
        raise _invalid(f"Idempotency keys starting with {SYSTEM_KEY_PREFIX!r} are reserved", "idempotency_key")


_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

#: Computed amounts are stored with 8 decimal places (``NUMERIC(20, 8)``); totals are stated the same way.
_STORED_SCALE = Decimal("0.00000001")

#: Batch size of the range recompute.
RECOMPUTE_BATCH = 500


def live_usage_projects() -> ColumnElement[bool]:
    """Keep unassigned usage and hide usage attached to a project being purged."""
    deleting = select(Project.id).where(Project.deleting_at.is_not(None))
    return or_(AiUsageEntry.project_id.is_(None), AiUsageEntry.project_id.not_in(deleting))


def _invalid(message: str, field_name: str, code: str = "ai_usage_invalid") -> AppError:
    return AppError(code=code, message=message, status_code=422, field=field_name)


#: The one answer to a refused "on behalf of" request. Whoever may not log
#: for others gets it for every target, existing or not, active or not, member
#: or not, so the answer never tells which logins exist.
ON_BEHALF_REFUSED = "You cannot log AI usage for this user here"


def issue_subtree_ids(issue_id: int) -> Select[tuple[int]]:
    """The ids of issue *issue_id* and of every issue below it (sub-issues, their sub-issues, ...).

    One recursive CTE down ``parent_id`` (the nested-set columns are not
    trusted for this), stopped at ``MAX_HIERARCHY_DEPTH`` levels so a corrupted
    cycle cannot run forever. Visibility is not part of it.
    """
    child = aliased(Issue)
    tree = (
        select(Issue.id.label("id"), literal(0).label("level"))
        .where(Issue.id == issue_id)
        .cte("ai_usage_issue_tree", recursive=True)
    )
    tree = tree.union_all(
        select(child.id, tree.c.level + 1).where(child.parent_id == tree.c.id, tree.c.level < MAX_HIERARCHY_DEPTH)
    )
    return select(tree.c.id)


def issue_subtree_clause(issue_id: int) -> ColumnElement[bool]:
    """Entries on issue *issue_id* or on any issue below it (:func:`issue_subtree_ids`).

    Visibility is not part of it: callers add the usual visibility
    conditions, so entries on sub-issues the reader cannot see stay hidden.
    """
    return AiUsageEntry.issue_id.in_(issue_subtree_ids(issue_id))


def on_behalf_refused() -> PermissionDeniedError:
    """The 403 of a refused "on behalf of" request (see ``ON_BEHALF_REFUSED``)."""
    return PermissionDeniedError(ON_BEHALF_REFUSED, field="on_behalf_of")


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------


@dataclass
class AiUsageInput:
    """One bucket of usage as a client or a person sends it (raw values; validated by the service).

    ``tokens`` and ``long_context`` map token classes to counts. ``cost_type``
    ``None`` lets the server default it from the billing account the usage
    resolves to (see :mod:`specivo.services.ai_billing_resolution`).
    """

    tool: str
    model: str
    usage_date: date
    provider: str | None = None
    tokens: Mapping[str, Any] = field(default_factory=dict)
    long_context: Mapping[str, Any] | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    request_count: int = 0
    cost_type: str | None = None
    reported_cost: Money | None = None
    project_id: int | None = None
    issue_id: int | None = None
    attribution_method: str | None = None
    external_session_id: str | None = None
    git_branch: str | None = None
    repo_hint: str | None = None
    client_name: str | None = None
    client_version: str | None = None
    comments: str | None = None
    idempotency_key: str | None = None
    #: Raw id of the backend the usage went through; only selects a billing account.
    route: str | None = None
    #: Slug of the billing account the record names (see :mod:`specivo.services.ai_billing_resolution`).
    billing_account: str | None = None
    #: The client's parent session (a subagent's, a branch's); opaque, like ``external_session_id``.
    parent_session_id: str | None = None
    #: A run with nobody in the loop (cron, scheduled).
    unattended: bool = False
    #: The agent profile or home the usage came from.
    profile: str | None = None
    #: The measured active time of the bucket; reporter records only (``None``: not measured).
    active_time: ActiveTime | None = None


@dataclass(frozen=True, slots=True)
class BillingOverride:
    """The billing a person sets on an entry: an account (whose payer becomes the entry's) or a payer alone.

    The account is named by id, or by slug (``account_slug``, looked up
    among the entry user's own accounts first, then the instance's, only
    after the edit check, so a caller who may not edit learns nothing about
    which slugs exist). All ``None`` is no override: it clears one, like
    passing ``None`` for :data:`BILLING_OVERRIDE`. A payer sent with an
    account must be the account's.
    """

    account_id: int | None = None
    payer: str | None = None
    account_slug: str | None = None

    @property
    def is_clear(self) -> bool:
        return self.account_id is None and self.account_slug is None and self.payer is None


@dataclass(frozen=True, slots=True)
class ModelSuggestion:
    """A model name for a report's model filter, with its provider and the other names it is priced under."""

    model: str
    provider: str
    aliases: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class UpsertResult:
    """What an upsert did: ``created``, ``updated`` or ``unchanged`` (nothing written).

    ``billing_slug_unknown``: the record named a billing account slug the
    user has no account for; the account was resolved from the other rules.
    """

    entry: AiUsageEntry
    status: str
    billing_slug_unknown: bool = False


@dataclass(frozen=True, slots=True)
class RecomputeOutcome:
    """A range recompute: how many entries it read and changed, and the totals per currency before and after."""

    entries: int
    changed: int
    before: dict[str, dict[str, str]]
    after: dict[str, dict[str, str]]


@dataclass
class EntryReferences:
    """What a page of entries names: users by id, project keys by id, and the issue keys the reader may see."""

    users: dict[int, User] = field(default_factory=dict)
    project_keys: dict[int, str] = field(default_factory=dict)
    issue_keys: dict[int, str] = field(default_factory=dict)
    #: Names of the API keys that reported entries for someone else ("logged by X via key Y").
    key_names: dict[int, str] = field(default_factory=dict)
    #: The billing accounts of the entries that the reader may see (instance ones, their own; all for admins).
    accounts: dict[int, AiBillingAccount] = field(default_factory=dict)


#: How many unpriced models a summary or report names.
UNPRICED_MODELS_SHOWN = 5


async def unpriced_models(
    session: AsyncSession, conditions: Sequence[ColumnElement[bool]], limit: int = UNPRICED_MODELS_SHOWN
) -> list[tuple[str, int]]:
    """The models of the unpriced entries matching *conditions*, most entries first."""
    from specivo.services.ai_usage_rollup import usage_source

    source = usage_source(conditions, [AiUsageEntry.model])
    model, count = source.column(AiUsageEntry.model), source.unpriced()
    # On the entries, read the unpriced ones only (the rollup has a count per key instead).
    unpriced = [] if source.rollup else [AiUsageEntry.cost_basis == "unpriced"]
    stmt = (
        select(model, count)
        .select_from(source.table)
        .where(*source.conditions, *unpriced)
        .group_by(model)
        .having(count > 0)
        .order_by(count.desc(), model)
        .limit(limit)
    )
    return [(model or "", int(count)) for model, count in (await session.execute(stmt)).all()]


@dataclass
class UsageSummary:
    """Totals of a filtered set of entries, excluded ones left out (see ``summarize_entries``).

    ``tokens`` holds each class summed over both buckets (base and long-context).
    ``marginal`` and ``api_equivalent`` hold one amount per day and currency,
    ready for ``ExchangeRateService.summarize``.
    """

    entries: int = 0
    excluded: int = 0
    #: Counted entries without a price for their model and date (they add 0).
    unpriced: int = 0
    #: The models of those entries, most entries first (at most ``UNPRICED_MODELS_SHOWN``).
    unpriced_models: list[tuple[str, int]] = field(default_factory=list)
    tokens: dict[str, int] = field(default_factory=dict)
    marginal: list[tuple[Money, date]] = field(default_factory=list)
    api_equivalent: list[tuple[Money, date]] = field(default_factory=list)

    @property
    def total_tokens(self) -> int:
        return sum(self.tokens.values())


class _Totals:
    def __init__(self) -> None:
        self.sums: dict[str, dict[str, Decimal]] = {"marginal": {}, "api_equivalent": {}}

    def add(self, entry: AiUsageEntry) -> None:
        for name in ("marginal", "api_equivalent"):
            amount = getattr(entry, f"{name}_amount")
            currency = getattr(entry, f"{name}_currency")
            if amount is not None and currency is not None:
                bucket = self.sums[name]
                bucket[currency] = bucket.get(currency, Decimal(0)) + amount

    def as_details(self) -> dict[str, dict[str, str]]:
        return {
            name: {code: format_decimal_plain(total.quantize(_STORED_SCALE)) for code, total in sorted(values.items())}
            for name, values in self.sums.items()
        }


def _cost_snapshot(entry: AiUsageEntry) -> tuple[Any, ...]:
    return (
        entry.price_id,
        entry.priced_at,
        entry.marginal_amount,
        entry.marginal_currency,
        entry.api_equivalent_amount,
        entry.api_equivalent_currency,
        entry.cost_basis,
    )


def _billing_snapshot(entry: AiUsageEntry) -> tuple[Any, ...]:
    return (entry.billing_method, entry.billing_account_id, entry.payer, entry.cost_type, entry.subscription_id)


def _iso(value: datetime | date | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return value.isoformat()


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


def _billed_as(user_id: int) -> ColumnElement[bool]:
    """Entries billed as *user_id*: theirs and those of the agents that work for them."""
    agents = select(User.id).where(User.works_for_id == user_id)
    return or_(AiUsageEntry.user_id == user_id, AiUsageEntry.user_id.in_(agents))


class AiUsageService:
    """Visibility, authorization, writes and costs of AI usage entries."""

    # -- visibility -------------------------------------------------------------

    @staticmethod
    def _issue_visible(issues: ColumnElement[bool] | None) -> ColumnElement[bool] | None:
        """Entries without an issue or on an issue matching *issues* (None: every issue).

        The issue is looked up per entry (``EXISTS``), as for time entries: an
        ``IN`` over every visible issue is a subplan PostgreSQL hashes only
        while it fits ``work_mem`` (an administrator's covers nearly all issues).
        """
        if issues is None:
            return None
        on_issue = select(Issue.id).where(Issue.id == AiUsageEntry.issue_id, issues).correlate_except(Issue).exists()
        return or_(AiUsageEntry.issue_id.is_(None), on_issue)

    @staticmethod
    async def _admin_issue_clause(session: AsyncSession, project_id: int | None = None) -> ColumnElement[bool] | None:
        """The entries an administrator reads: all but those on issues of projects with issue tracking off.

        Administrators see every other issue, so the per-issue ``EXISTS`` reduces
        to the entry's project, which is always its issue's (writes refuse
        another, a move moves the entries). None, so reports keep the daily
        rollup, unless some entry is on an issue of such a project (only issues
        from before the switch can carry one: a new entry needs a visible
        issue); then the clause names ``issue_id``, which the rollup lacks.
        """
        off = module_off_projects(project_id)
        on_hidden_issue = select(AiUsageEntry.id).where(
            AiUsageEntry.issue_id.is_not(None), AiUsageEntry.project_id.in_(off)
        )
        if not await session.scalar(select(on_hidden_issue.exists())):
            return None
        return or_(
            AiUsageEntry.issue_id.is_(None),
            AiUsageEntry.project_id.is_(None),
            AiUsageEntry.project_id.not_in(off.scalar_subquery()),
        )

    async def visible_entries_clause(
        self, session: AsyncSession, user: User, project: Project
    ) -> ColumnElement[bool] | None:
        """Return the predicate limiting *project*'s entries to those *user* may read, or None for all of them.

        See the module docstring for the rules. Callers still limit the query
        to ``project_id = project.id``. An agent working for a person reads an
        entry only when the person may too, each by this whole rule
        (``issue_read_rule.for_both``).
        """
        from specivo.services import issue_read_rule

        if project.deleting_at is not None or user.is_anonymous or not project_in_scope(project.id):
            return false()

        async def rule(reader: User) -> ColumnElement[bool] | None:
            return await self._entries_clause(session, reader, project, issue_read_rule.own_ids(reader, user))

        return await issue_read_rule.for_both(session, user, rule)

    async def _entries_clause(
        self, session: AsyncSession, user: User, project: Project, own_ids: tuple[int, ...]
    ) -> ColumnElement[bool] | None:
        """:meth:`visible_entries_clause` for *user* alone, the entries of *own_ids* counting as *user*'s own."""
        from specivo.services.issue_service import IssueService
        from specivo.services.permission_service import ai_usage_visibility

        own = AiUsageEntry.user_id.in_(own_ids)
        if admin_reaches(user, project.id):
            # Every entry but those on issues it cannot see (issue tracking off), kept rollup-friendly.
            hidden = await self._admin_issue_clause(session, project.id)
            return None if hidden is None else or_(own, hidden)
        issues = await IssueService().project_visible_issues_clause(session, user, project, bind=False)
        if issues is not None:
            issues = and_(Issue.project_id == project.id, issues)
        issue_ok = self._issue_visible(issues)
        if await ai_usage_visibility(session, user, project) == AI_USAGE_VISIBILITY_ALL:
            if issue_ok is None:
                return None
            return or_(own, issue_ok)
        reported: ColumnElement[bool] = AiUsageEntry.reporter_user_id.in_(own_ids)
        if issue_ok is not None:
            reported = and_(reported, issue_ok)
        return or_(own, reported)

    async def _entries_clause_any(
        self, session: AsyncSession, user: User, own_ids: tuple[int, ...]
    ) -> ColumnElement[bool] | None:
        """:meth:`visible_entries_clause_any` for *user* alone (*own_ids* counting as own), before the key limit."""
        from specivo.services.issue_service import IssueService
        from specivo.services.permission_service import Permission, entry_visibility_projects

        if acts_as_admin(user):
            # Every entry but those on issues it cannot see (a project with issue tracking off), rollup-friendly.
            hidden = await self._admin_issue_clause(session)
            return None if hidden is None else or_(AiUsageEntry.user_id.in_(own_ids), hidden)
        projects = await entry_visibility_projects(session, user, Permission.VIEW_AI_USAGE, "ai_usage_visibility")
        others: ColumnElement[bool] = or_(
            AiUsageEntry.reporter_user_id.in_(own_ids), projects.clause(AiUsageEntry.project_id)
        )
        issue_ok = self._issue_visible(await IssueService().visible_issues_clause(session, user, bind=False))
        if issue_ok is not None:
            others = and_(others, issue_ok)
        return or_(AiUsageEntry.user_id.in_(own_ids), others)

    async def visible_entries_clause_any(self, session: AsyncSession, user: User) -> ColumnElement[bool] | None:
        """Return the cross-project form of ``visible_entries_clause``, or None for no limit.

        The membership roles granting ``view_ai_usage`` are read in one query
        (``permission_service.entry_visibility_projects``, shared with time
        entries). Narrowed to the authenticating API key's project limit, under
        which unassigned entries are visible only where that key reported them.
        """
        from specivo.services import issue_read_rule

        if user.is_anonymous:
            return false()

        async def rule(reader: User) -> ColumnElement[bool] | None:
            return await self._entries_clause_any(session, reader, issue_read_rule.own_ids(reader, user))

        visible = await issue_read_rule.for_both(session, user, rule)
        live = live_usage_projects()
        clause = live if visible is None else and_(visible, live)
        if not is_limited_key():
            return clause
        key_id = limited_key_id()
        in_scope = scope_clause(AiUsageEntry.project_id)
        unassigned_by_key: ColumnElement[bool] = (
            and_(AiUsageEntry.project_id.is_(None), AiUsageEntry.reporter_api_key_id == key_id)
            if key_id is not None
            else false()
        )
        limit = or_(in_scope if in_scope is not None else false(), unassigned_by_key)
        return and_(clause, limit)

    async def get_visible(self, session: AsyncSession, entry_id: int, user: User) -> AiUsageEntry:
        """Return entry *entry_id* if *user* may read it; otherwise 404, so ids cannot be probed."""
        clause = await self.visible_entries_clause_any(session, user)
        stmt = select(AiUsageEntry).where(AiUsageEntry.id == entry_id)
        if clause is not None:
            stmt = stmt.where(clause)
        entry = (await session.execute(stmt)).scalar_one_or_none()
        if entry is None:
            raise NotFoundError(f"AI usage entry {entry_id} not found")
        return entry

    async def list_entries(  # noqa: PLR0913
        self,
        session: AsyncSession,
        viewer: User,
        *,
        project: Project | None = None,
        user_id: int | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        tool: str | None = None,
        model: str | None = None,
        cost_type: str | None = None,
        issue_id: int | None = None,
        source: str | None = None,
        provider: str | None = None,
        branch: str | None = None,
        without_issue: bool = False,
        without_branch: bool = False,
        excluded: bool | None = None,
        unassigned: bool | None = None,
        issue_tree_id: int | None = None,
        external_session_id: str | None = None,
        planning: PlanningFilter | None = None,
        unattended: bool | None = None,
        profile: str | None = None,
        without_profile: bool = False,
        billing: BillingFilter | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[AiUsageEntry], int]:
        """Entries *viewer* may read, newest day first; in *project* when given. Returns ``(page, total)``.

        Filters: *model* matches the aliases of its price rows too;
        *provider* and *branch* match exactly (``without_issue`` /
        ``without_branch`` keep entries without one); *excluded* ``True`` /
        ``False`` keeps only excluded / counted entries (None: both);
        *unassigned* ``True`` / ``False`` keeps only entries without / with a
        project; *issue_tree_id* keeps the entries of that issue and of every
        issue below it (:func:`issue_subtree_clause`); *external_session_id*
        keeps the entries of one agent session (the id the reporter sends);
        *planning* keeps the entries of one release or sprint, or of none
        (:mod:`specivo.services.ai_spend_planning`); *unattended* ``True`` /
        ``False`` keeps only unattended / attended usage; *profile* matches the
        agent profile exactly (``without_profile`` keeps entries without one);
        *billing* the payer, billing account, route and scope filters
        (:class:`specivo.services.ai_spend_billing.BillingFilter`).
        """
        conditions = await self._list_conditions(
            session,
            viewer,
            project=project,
            user_id=user_id,
            date_from=date_from,
            date_to=date_to,
            tool=tool,
            model=model,
            cost_type=cost_type,
            issue_id=issue_id,
            source=source,
            provider=provider,
            branch=branch,
            without_issue=without_issue,
            without_branch=without_branch,
            excluded=excluded,
            unassigned=unassigned,
            issue_tree_id=issue_tree_id,
            external_session_id=external_session_id,
            planning=planning,
            unattended=unattended,
            profile=profile,
            without_profile=without_profile,
            billing=billing,
        )
        total = await session.scalar(select(func.count()).select_from(AiUsageEntry).where(*conditions)) or 0
        if limit == 0 or not total:
            # Only the count was asked for, or there is nothing to page through.
            return [], int(total)
        rows = (
            (
                await session.execute(
                    select(AiUsageEntry)
                    .where(*conditions)
                    .order_by(AiUsageEntry.usage_date.desc(), AiUsageEntry.id.desc())
                    .offset(offset)
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        return list(rows), int(total)

    async def summarize_entries(  # noqa: PLR0913
        self,
        session: AsyncSession,
        viewer: User,
        *,
        project: Project | None = None,
        user_id: int | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        tool: str | None = None,
        model: str | None = None,
        cost_type: str | None = None,
        issue_id: int | None = None,
        source: str | None = None,
        provider: str | None = None,
        branch: str | None = None,
        without_issue: bool = False,
        without_branch: bool = False,
        unassigned: bool | None = None,
        planning: PlanningFilter | None = None,
        unattended: bool | None = None,
        profile: str | None = None,
        without_profile: bool = False,
        billing: BillingFilter | None = None,
    ) -> UsageSummary:
        """Totals of the entries ``list_entries`` would return with the same filters, excluded ones left out.

        Two grouped queries: the token sums, and the costs per day and
        currency (so the caller converts each day at its own rate, see
        ``ExchangeRateService.summarize``). Each class sums both token buckets
        (base and long-context). The number of excluded entries matching the
        filters is counted apart.
        """
        conditions = await self._list_conditions(
            session,
            viewer,
            project=project,
            user_id=user_id,
            date_from=date_from,
            date_to=date_to,
            tool=tool,
            model=model,
            cost_type=cost_type,
            issue_id=issue_id,
            source=source,
            provider=provider,
            branch=branch,
            without_issue=without_issue,
            without_branch=without_branch,
            unassigned=unassigned,
            planning=planning,
            unattended=unattended,
            profile=profile,
            without_profile=without_profile,
            billing=billing,
        )
        counted = AiUsageEntry.excluded_at.is_(None)
        row = (
            await session.execute(
                select(
                    func.count().filter(counted),
                    func.count().filter(AiUsageEntry.excluded_at.is_not(None)),
                    func.count().filter(counted, AiUsageEntry.cost_basis == "unpriced"),
                    *[func.coalesce(func.sum(AiUsageEntry.class_total(c)).filter(counted), 0) for c in TOKEN_CLASSES],
                ).where(*conditions)
            )
        ).one()
        summary = UsageSummary(
            entries=int(row[0]),
            excluded=int(row[1]),
            unpriced=int(row[2]),
            tokens={c: int(v) for c, v in zip(TOKEN_CLASSES, row[3:], strict=True)},
        )
        if summary.unpriced:
            summary.unpriced_models = await unpriced_models(session, [*conditions, counted])
        for name in ("marginal", "api_equivalent"):
            amount = getattr(AiUsageEntry, f"{name}_amount")
            currency = getattr(AiUsageEntry, f"{name}_currency")
            stmt = (
                select(AiUsageEntry.usage_date, currency, func.sum(amount))
                .where(*conditions, counted, amount.is_not(None), currency.is_not(None))
                .group_by(AiUsageEntry.usage_date, currency)
                .order_by(AiUsageEntry.usage_date, currency)
            )
            items = [(Money(total, code), day) for day, code, total in (await session.execute(stmt)).all()]
            setattr(summary, name, items)
        return summary

    async def entry_conditions(self, session: AsyncSession, viewer: User, **filters: Any) -> list[ColumnElement[bool]]:
        """The WHERE conditions ``list_entries`` would use for *filters*, visibility included.

        For a caller that counts entries inside a query of its own (the issue
        page's tab counts) instead of running ``list_entries``.
        """
        return await self._list_conditions(session, viewer, **filters)

    async def _list_conditions(  # noqa: C901, PLR0912, PLR0913
        self,
        session: AsyncSession,
        viewer: User,
        *,
        project: Project | None = None,
        user_id: int | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        tool: str | None = None,
        model: str | None = None,
        cost_type: str | None = None,
        issue_id: int | None = None,
        source: str | None = None,
        provider: str | None = None,
        branch: str | None = None,
        without_issue: bool = False,
        without_branch: bool = False,
        excluded: bool | None = None,
        unassigned: bool | None = None,
        issue_tree_id: int | None = None,
        external_session_id: str | None = None,
        planning: PlanningFilter | None = None,
        unattended: bool | None = None,
        profile: str | None = None,
        without_profile: bool = False,
        billing: BillingFilter | None = None,
    ) -> list[ColumnElement[bool]]:
        """The WHERE conditions of ``list_entries`` and ``summarize_entries``, visibility included."""
        conditions: list[ColumnElement[bool]] = []
        if project is not None:
            conditions.append(AiUsageEntry.project_id == project.id)
            visible = await self.visible_entries_clause(session, viewer, project)
        else:
            visible = await self.visible_entries_clause_any(session, viewer)
        if visible is not None:
            conditions.append(visible)
        if user_id is not None:
            conditions.append(AiUsageEntry.user_id == user_id)
        if date_from is not None:
            conditions.append(AiUsageEntry.usage_date >= date_from)
        if date_to is not None:
            conditions.append(AiUsageEntry.usage_date <= date_to)
        if tool:
            conditions.append(AiUsageEntry.tool_slug == tool.strip().lower())
        if model and model.strip():
            conditions.append(AiUsageEntry.model.in_(await self.model_names(session, None, model)))
        if cost_type:
            if cost_type not in AI_USAGE_COST_TYPES:
                raise _invalid(f"cost_type must be one of {', '.join(AI_USAGE_COST_TYPES)}", "cost_type")
            conditions.append(AiUsageEntry.cost_type == cost_type)
        if source:
            if source not in AI_USAGE_SOURCES:
                raise _invalid(f"source must be one of {', '.join(AI_USAGE_SOURCES)}", "source")
            conditions.append(AiUsageEntry.source == source)
        if issue_id is not None:
            conditions.append(AiUsageEntry.issue_id == issue_id)
        if without_issue:
            conditions.append(AiUsageEntry.issue_id.is_(None))
        if issue_tree_id is not None:
            conditions.append(issue_subtree_clause(issue_tree_id))
        if external_session_id is not None and external_session_id.strip():
            conditions.append(AiUsageEntry.external_session_id == external_session_id.strip())
        if provider and provider.strip():
            conditions.append(AiUsageEntry.provider == (normalize_provider(provider) or provider.strip().lower()))
        if branch and branch.strip():
            conditions.append(AiUsageEntry.git_branch == branch.strip())
        if without_branch:
            conditions.append(AiUsageEntry.git_branch.is_(None))
        if unattended is not None:
            conditions.append(AiUsageEntry.unattended.is_(unattended))
        if profile and profile.strip():
            conditions.append(AiUsageEntry.profile == profile.strip())
        if without_profile:
            conditions.append(AiUsageEntry.profile.is_(None))
        if billing is not None:
            conditions.extend(billing.conditions())
        if excluded is not None:
            conditions.append(AiUsageEntry.excluded_at.is_not(None) if excluded else AiUsageEntry.excluded_at.is_(None))
        if unassigned is not None:
            conditions.append(AiUsageEntry.project_id.is_(None) if unassigned else AiUsageEntry.project_id.is_not(None))
        if planning is not None and planning.active:
            visibility = await planning_visibility(session, viewer)
            conditions.extend(planning_conditions(planning, AiUsageEntry.issue_id, visibility))
        return conditions

    # -- authorization ------------------------------------------------------------

    @staticmethod
    def require_valid_target(target: User) -> None:
        """Refuse a target nobody can log usage for: the anonymous user, system accounts, inactive accounts."""
        if target.is_anonymous or target.is_system_principal or target.status != "active":
            raise _invalid("AI usage can be logged only for an active user", "on_behalf_of", "ai_usage_target_invalid")

    @staticmethod
    async def is_active_member(session: AsyncSession, target: User, project: Project) -> bool:
        """Whether *target* is active and a member of *project*, directly or through a user group."""
        from specivo.services.permission_service import member_principal_clause

        if target.status != "active" or target.is_anonymous:
            return False
        found = await session.scalar(
            select(exists().where(Member.project_id == project.id, member_principal_clause(target.id)))
        )
        return bool(found)

    async def require_can_log(
        self,
        session: AsyncSession,
        actor: User,
        target: User,
        project: Project | None,
        issue_id: int | None = None,
        *,
        request: Request | None = None,
        audit: bool = True,
    ) -> None:
        """Raise unless *actor* may log AI usage in *target*'s name in *project* (None: unassigned).

        - 404 for a project the actor cannot reach, and for an issue that does
          not exist or that the actor cannot see;
        - 403 without ``log_ai_usage`` (own usage) or
          ``log_ai_usage_for_others`` (someone else's) there, and for
          unassigned usage in someone else's name unless the actor is an
          administrator;
        - 422 ``ai_usage_target_not_member`` when the target is not an active
          member of the project; 422 for an issue of another project, or an
          issue without a project;
        - 403 ``on_behalf_of_not_permitted`` when the actor is an agent working
          for a person who could not log it (``ai_usage_write_guard.ai_usage_log``),
          audited unless *audit* is False (a probe that drops what it may not use).
        """
        from specivo.services.issue_service import IssueService
        from specivo.services.permission_service import Permission, check_permission
        from specivo.services.project_service import ProjectService

        if actor.is_anonymous:
            raise PermissionDeniedError("Sign in to log AI usage")
        on_behalf = target.id != actor.id
        if not on_behalf:
            self.require_valid_target(target)
        if project is None:
            if issue_id is not None:
                raise ValidationError(message="An issue needs its project", field="issue_id")
            if on_behalf:
                if not is_global_admin(actor):
                    raise on_behalf_refused()
                self.require_valid_target(target)
            await ai_usage_write_guard.ai_usage_log(session, actor, target, None, None, audit=audit)
            return
        await ProjectService().require_project_access(session, project, actor)
        permission = Permission.LOG_AI_USAGE_FOR_OTHERS if on_behalf else Permission.LOG_AI_USAGE
        if not await check_permission(actor, project.id, permission, session, request=request):
            # On behalf: the same refusal whatever the target, before anything about it is checked.
            raise (
                on_behalf_refused()
                if on_behalf
                else PermissionDeniedError(f"Permission '{permission}' denied for this project")
            )
        if on_behalf:
            self.require_valid_target(target)
        if on_behalf and not await self.is_active_member(session, target, project):
            raise _invalid(
                "The user is not an active member of this project",
                "on_behalf_of",
                "ai_usage_target_not_member",
            )
        if issue_id is not None:
            issue = await IssueService().get_by_id(session, issue_id, user=actor)
            if issue.project_id != project.id:
                raise ValidationError(message="The issue belongs to another project", field="issue_id")
        await ai_usage_write_guard.ai_usage_log(session, actor, target, project.id, issue_id, audit=audit)

    async def may_log_for_others(self, session: AsyncSession, actor: User, project: Project | None) -> bool:
        """Whether *actor* may log someone else's usage in *project* (None: unassigned, administrators only).

        For an agent working for a person, the person must be able to as well.
        """
        if not await self._actor_logs_for_others(session, actor, project):
            return False
        return project is None or await ai_usage_write_guard.ai_usage_person_logs_for_others(
            session, actor, [project.id]
        )

    @staticmethod
    async def _actor_logs_for_others(session: AsyncSession, actor: User, project: Project | None) -> bool:
        from specivo.services.permission_service import Permission, check_permission

        if actor.is_anonymous:
            return False
        if project is None:
            return is_global_admin(actor)
        return await check_permission(actor, project.id, Permission.LOG_AI_USAGE_FOR_OTHERS, session)

    async def may_log_for_others_anywhere(self, session: AsyncSession, actor: User) -> bool:
        """Whether *actor* may log someone else's usage in at least one project (or unassigned, as an admin).

        Narrowed to the authenticating API key's project limit, like
        ``check_permission``.
        """
        from specivo.services.permission_service import (
            Permission,
            member_principal_clause,
            projects_granting,
        )

        if actor.is_anonymous:
            return False
        if is_global_admin(actor):
            return True
        stmt = select(Project)
        if not acts_as_admin(actor):
            stmt = stmt.where(Project.id.in_(select(Member.project_id).where(member_principal_clause(actor.id))))
        projects = (await session.execute(stmt)).scalars().all()
        granted = await projects_granting(session, actor, projects, Permission.LOG_AI_USAGE_FOR_OTHERS)
        return bool(granted) and await ai_usage_write_guard.ai_usage_person_logs_for_others(session, actor, granted)

    async def loggable_projects(self, session: AsyncSession, actor: User) -> list[Project]:
        """The projects *actor* may log their own AI usage in (``log_ai_usage``), by name.

        For pickers: the manual entry form and the bulk reassignment.
        """
        from specivo.services.permission_service import Permission, projects_granting
        from specivo.services.project_service import ProjectService

        if actor.is_anonymous:
            return []
        projects, _total = await ProjectService().list_projects(session, actor, limit=1000)
        granted = await projects_granting(session, actor, projects, Permission.LOG_AI_USAGE)
        return [p for p in projects if p.id in granted]

    async def resolve_target(
        self, session: AsyncSession, actor: User, login: str | None, project: Project | None
    ) -> User:
        """The user named by *login* (``on_behalf_of``) for usage logged in *project*; the actor when empty.

        Login enumeration: whoever may not log for others in *project*
        gets the one refusal of :func:`on_behalf_refused` (an agent whose
        person may not: the audited ``on_behalf_of_not_permitted``) for every
        login but their own (and an agent's person's), whether it
        exists, is inactive, is not a member or is fine. Only those who may
        learn the difference get ``ai_usage_target_unknown``; the target's
        validity and membership are checked by ``require_can_log``.
        """
        name = (login or "").strip()
        if not name:
            return actor
        if name.lower() == actor.login.lower():
            return actor
        person = await ai_usage_write_guard.ai_usage_person_target(session, actor, name)
        if person is not None:
            return person
        if not await self._actor_logs_for_others(session, actor, project):
            raise on_behalf_refused()
        await ai_usage_write_guard.ai_usage_log_for_others(session, actor, project.id if project else None)
        user = await self.user_by_login(session, name)
        if user is None:
            raise _invalid(f"No user with the login '{name}'", "on_behalf_of", "ai_usage_target_unknown")
        return user

    @staticmethod
    async def user_by_login(session: AsyncSession, login: str) -> User | None:
        """The real user with *login* (any case), or None: system accounts (``$git``, the anonymous user) never match.

        Every login argument of AI usage (the MCP tools' ``user_login`` and
        ``user``, on-behalf logging, the ingest API) resolves through here, so a
        system account is "no such user" everywhere, as in the person filter
        (``people_clause``).
        """
        from specivo.services.anonymous_user_service import real_users_clause

        stmt = select(User).where(func.lower(User.login) == login.strip().lower(), real_users_clause())
        return (await session.execute(stmt)).scalar_one_or_none()

    # -- people of a report ------------------------------------------------------------

    async def people_clause(self, session: AsyncSession, viewer: User, project: Project | None) -> ColumnElement[bool]:
        """The users a report's person filter may name for *viewer*: never a system account.

        With *project*: the people with an entry there that *viewer* may read
        (excluded ones too, the AI usage tab lists them), so the filter never
        names more people than the report or the entry list could show. Without
        one (the instance report, administrators only): everyone with an entry
        a subscription or a company seat, whose fee the instance report counts.
        """
        from specivo.models.ai_subscription import AiSubscription, AiSubscriptionMember
        from specivo.services.anonymous_user_service import real_users_clause

        if project is None:
            if not is_global_admin(viewer):
                raise PermissionDeniedError("Only administrators can see the instance AI spend report")
            held = or_(
                exists().where(AiUsageEntry.user_id == User.id),
                exists().where(AiSubscription.user_id == User.id),
                exists().where(AiSubscriptionMember.user_id == User.id),
            )
            return and_(real_users_clause(), held)
        conditions = await self._list_conditions(session, viewer, project=project)
        return and_(real_users_clause(), exists().where(AiUsageEntry.user_id == User.id, *conditions))

    async def search_people(
        self,
        session: AsyncSession,
        viewer: User,
        project: Project | None,
        query: str | None = None,
        *,
        offset: int = 0,
        limit: int = 20,
    ) -> list[User]:
        """A page of :meth:`people_clause`'s users, by display name; *query* matches login or name (substring)."""
        stmt = select(User).where(await self.people_clause(session, viewer, project))
        q = (query or "").strip()
        if q:
            pattern = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            stmt = stmt.where(
                or_(User.login.ilike(pattern, escape="\\"), User.display_name.ilike(pattern, escape="\\"))
            )
        display = func.lower(func.coalesce(func.nullif(User.display_name, ""), User.login))
        stmt = stmt.order_by(display, func.lower(User.login), User.id).offset(offset).limit(limit)
        return list((await session.execute(stmt)).scalars().all())

    async def search_models(
        self,
        session: AsyncSession,
        viewer: User,
        project: Project | None,
        query: str | None = None,
        *,
        offset: int = 0,
        limit: int = 20,
    ) -> list[ModelSuggestion]:
        """A page of model names for a report's model filter, by name: the price list's and the usage's.

        *query* matches the name or an alias (substring, any case). Usage
        names count only from the entries *viewer* may read: in *project*, or
        on the instance report (administrators only, 403 otherwise). Each
        name carries the provider and the other names the price list knows it
        by, which the filter also matches (:meth:`model_names`).
        """
        if project is None and not is_global_admin(viewer):
            raise PermissionDeniedError("Only administrators can see the instance AI spend report")
        q = (query or "").strip().lower()
        pattern = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        priced = select(AiModelPrice.model.label("model"), AiModelPrice.provider.label("provider"))
        used = select(AiUsageEntry.model.label("model"), AiUsageEntry.provider.label("provider")).where(
            AiUsageEntry.model != "", *await self._list_conditions(session, viewer, project=project)
        )
        if q:
            alias_text = func.lower(func.array_to_string(AiModelPrice.aliases, " "))
            priced = priced.where(
                or_(func.lower(AiModelPrice.model).like(pattern, escape="\\"), alias_text.like(pattern, escape="\\"))
            )
            used = used.where(func.lower(AiUsageEntry.model).like(pattern, escape="\\"))
        names = priced.union(used).subquery()
        stmt = (
            select(names.c.model, func.min(names.c.provider))
            .group_by(names.c.model)
            .order_by(func.lower(names.c.model), names.c.model)
            .offset(offset)
            .limit(limit)
        )
        rows = (await session.execute(stmt)).all()
        aliases: dict[str, set[str]] = {}
        if rows:
            alias_rows = await session.execute(
                select(AiModelPrice.model, AiModelPrice.aliases).where(AiModelPrice.model.in_([m for m, _p in rows]))
            )
            for model, names_ in alias_rows.all():
                aliases.setdefault(model, set()).update(names_ or [])
        return [
            ModelSuggestion(model=m, provider=p or "", aliases=tuple(sorted(aliases.get(m, set()) - {m})))
            for m, p in rows
        ]

    async def person_in_scope(
        self,
        session: AsyncSession,
        viewer: User,
        project: Project | None,
        *,
        user_id: int | None = None,
        login: str = "",
    ) -> User | None:
        """The user *user_id* (or *login*, any case) when the person filter may name them for *viewer*, else None."""
        stmt = select(User).where(await self.people_clause(session, viewer, project))
        if user_id is not None:
            stmt = stmt.where(User.id == user_id)
        elif login.strip():
            stmt = stmt.where(func.lower(User.login) == login.strip().lower())
        else:
            return None
        return (await session.execute(stmt.limit(1))).scalar_one_or_none()

    async def can_edit(self, session: AsyncSession, actor: User, entry: AiUsageEntry) -> bool:
        """Whether *actor* may change, exclude or include *entry*: its user, ``manage_ai_usage`` or an admin."""
        from specivo.services.permission_service import Permission, check_permission

        if actor.is_anonymous:
            return False
        if entry.project_id is None:
            if is_global_admin(actor):
                return True
        elif admin_reaches(actor, entry.project_id):
            return True
        if entry.user_id == actor.id:
            return True
        if entry.project_id is None:
            return False
        return await check_permission(actor, entry.project_id, Permission.MANAGE_AI_USAGE, session)

    def can_delete_locked(self, actor: User, entry: AiUsageEntry) -> bool:
        """Reporter and import entries are hard-deleted by administrators only."""
        if entry.project_id is None:
            return is_global_admin(actor)
        return admin_reaches(actor, entry.project_id)

    # -- validation ---------------------------------------------------------------

    async def validate(self, session: AsyncSession, data: AiUsageInput, *, source: str) -> None:
        """Raise the 422 the content of *data* would get (tool, model, dates, tokens, cost, texts); no authorization."""
        await self._validated(session, data, source=source)

    async def _validated(self, session: AsyncSession, data: AiUsageInput, *, source: str) -> dict[str, Any]:
        """Column values for *data*; the checks run in a fixed order, so the first invalid field is reported."""
        values = await self._validate_identity(session, data, source=source)
        values |= self._validate_timing(data)
        values |= await self._validate_counts(session, data)
        values |= self._validate_meta(data)
        values |= self._validate_active_time(data, source=source)
        return values

    @staticmethod
    def _validate_active_time(data: AiUsageInput, *, source: str) -> dict[str, Any]:
        """The measured active time columns: all ``None`` without it; only reporter records may carry it.

        The contract rules (span order and window, the length against the
        seconds) are checked when the record is parsed
        (:func:`specivo.core.ai_usage_ingest.parse_record`).
        """
        active = data.active_time
        if active is None:
            return {"active_seconds": None, "active_spans": None, "active_time_version": None}
        if source != "reporter":
            raise _invalid("Measured active time is only accepted from the reporter ingest", "active_seconds")
        if isinstance(active.seconds, bool) or not isinstance(active.seconds, int) or active.seconds < 0:
            raise _invalid("active_seconds must be a whole number of seconds, 0 or more", "active_seconds")
        return {
            "active_seconds": active.seconds,
            "active_spans": [Range(start, end, bounds="[)") for start, end in active.spans],
            "active_time_version": active.version,
        }

    @staticmethod
    async def _validate_identity(session: AsyncSession, data: AiUsageInput, *, source: str) -> dict[str, Any]:
        """The source, tool, provider and model."""
        from specivo.services.ai_subscription_service import AiToolService

        if source not in AI_USAGE_SOURCES:
            raise _invalid(f"Unknown source {source!r}", "source")
        tool = await AiToolService().ensure(session, data.tool)
        provider = normalize_provider(data.provider) if data.provider else None
        if data.provider and not provider:
            raise _invalid("Enter a provider such as anthropic or openai", "provider")
        provider = provider or tool.default_provider
        model = model_name_for(data.model or "", provider or "")
        if not model or len(model) > 200:
            raise _invalid("Enter a model name of at most 200 characters", "model")
        return {"tool_slug": tool.slug, "provider": provider, "model": model}

    def _validate_timing(self, data: AiUsageInput) -> dict[str, Any]:
        """The usage day and the optional start and end instants."""
        if not isinstance(data.usage_date, date) or isinstance(data.usage_date, datetime):
            raise _invalid("usage_date must be a date", "usage_date")
        latest = (utcnow() + FUTURE_TOLERANCE).date()
        if data.usage_date < EARLIEST_USAGE_DATE or data.usage_date > latest:
            raise _invalid(f"usage_date must lie between {EARLIEST_USAGE_DATE} and {latest}", "usage_date")
        started = self._instant(data.started_at, "started_at")
        ended = self._instant(data.ended_at, "ended_at")
        if started is not None and started.date() != data.usage_date:
            raise _invalid("started_at must fall on usage_date (a UTC day)", "started_at")
        day_start = utc_midnight(data.usage_date)
        if ended is not None and not day_start <= ended <= day_start + timedelta(days=1):
            raise _invalid("ended_at must fall on usage_date (a UTC day) or at its end", "ended_at")
        if started is not None and ended is not None and ended < started:
            raise _invalid("ended_at must not be before started_at", "ended_at")
        return {"usage_date": data.usage_date, "started_at": started, "ended_at": ended}

    async def _validate_counts(self, session: AsyncSession, data: AiUsageInput) -> dict[str, Any]:
        """Token buckets, the request count, the cost type and the reported cost."""
        try:
            tokens = check_tokens(dict(data.tokens or {}), "tokens")
            long_context = check_tokens(dict(data.long_context), "long_context") if data.long_context else None
        except ValueError as exc:
            raise _invalid(str(exc), "tokens") from None
        try:
            check_bucket_totals(tokens, long_context)
        except ValueError as exc:
            raise _invalid(str(exc), "long_context") from None
        if long_context is not None and not any(long_context.values()):
            long_context = None
        count = data.request_count
        if isinstance(count, bool) or not isinstance(count, int) or count < 0 or count > MAX_REQUEST_COUNT:
            raise _invalid(f"request_count must be between 0 and {MAX_REQUEST_COUNT}", "request_count")
        if data.cost_type is not None and data.cost_type not in AI_USAGE_COST_TYPES:
            raise _invalid(f"cost_type must be one of {', '.join(AI_USAGE_COST_TYPES)}", "cost_type")
        reported = await self._reported_cost(session, data.reported_cost)
        return {
            "request_count": count,
            **tokens,
            "long_context": long_context,
            "reported_cost_amount": reported.amount if reported is not None else None,
            "reported_cost_currency": reported.currency if reported is not None else None,
        }

    def _validate_meta(self, data: AiUsageInput) -> dict[str, Any]:
        """The attribution method, the context texts, the comments and the idempotency key."""
        method = data.attribution_method or ("explicit" if data.project_id is not None else "none")
        if method not in AI_USAGE_ATTRIBUTION_METHODS:
            raise _invalid("Unknown attribution method", "attribution_method")
        values: dict[str, Any] = {"attribution_method": method}
        for name, max_length in CONTEXT_MAX_LENGTHS.items():
            values[name] = self._text(getattr(data, name), name, max_length)
        values["comments"] = self._text(data.comments, "comments", COMMENTS_MAX_LENGTH)
        if values["profile"] is not None and _CONTROL_RE.search(values["profile"]):
            raise _invalid("profile must not contain control characters", "profile")
        if not isinstance(data.unattended, bool):
            raise _invalid("unattended must be true or false", "unattended")
        values["unattended"] = data.unattended
        if data.route is not None and not isinstance(data.route, str):
            raise _invalid("route must be text", "route")
        values["route"] = normalize_route(data.route)
        if data.billing_account is not None and normalize_account_slug(data.billing_account) is None:
            raise _invalid("billing_account is the slug of a billing account", "billing_account")
        key = (data.idempotency_key or "").strip() or None
        if key is not None and (len(key) > IDEMPOTENCY_KEY_MAX_LENGTH or not _KEY_RE.match(key)):
            raise _invalid(
                f"idempotency_key is at most {IDEMPOTENCY_KEY_MAX_LENGTH} printable characters without spaces",
                "idempotency_key",
            )
        values["idempotency_key"] = key
        return values

    @staticmethod
    def _instant(value: datetime | None, field_name: str) -> datetime | None:
        if value is None:
            return None
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise _invalid(f"{field_name} needs a time zone offset, for example 2026-11-06T09:30:00Z", field_name)
        return value.astimezone(UTC)

    @staticmethod
    def _text(value: str | None, field_name: str, max_length: int) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise _invalid(f"{field_name} must be text", field_name)
        text = value.strip()
        if "\x00" in text:
            raise _invalid(f"{field_name} must not contain NUL characters", field_name)
        if len(text) > max_length:
            raise _invalid(f"{field_name} can have at most {max_length} characters", field_name)
        return text or None

    @staticmethod
    async def _reported_cost(session: AsyncSession, value: Money | None) -> Money | None:
        if value is None:
            return None
        if not isinstance(value, Money):
            raise _invalid("reported_cost must be an amount with a currency", "reported_cost")
        if value.amount < 0:
            raise _invalid("reported_cost must not be negative", "reported_cost")
        if await session.get(Currency, value.currency) is None:
            raise _invalid(f"Unknown currency '{value.currency}'", "reported_cost", "currency_unknown")
        return value

    async def _project(self, session: AsyncSession, project_id: int | None) -> Project | None:
        if project_id is None:
            return None
        project = await session.get(Project, project_id)
        if project is None:
            raise NotFoundError(f"Project {project_id} not found")
        return project

    # -- costs ----------------------------------------------------------------------

    async def _billing(
        self,
        session: AsyncSession,
        *,
        user_id: int,
        values: Mapping[str, Any],
        requested: str | None,
        project: Project | None,
        account_slug: str | None = None,
        stored: AiUsageEntry | None = None,
        keep_named: bool = False,
        lookups: BillingLookups | None = None,
    ) -> BillingResolution:
        """The billing account, payer, cost type and subscription of usage *values* (``tool_slug``,
        ``provider``, ``usage_date``, ``started_at``, ``route``) in *project*.

        *stored* is the entry being written again: an account and payer a
        person set (``manual``) stay. With *keep_named* (a re-resolution
        without the record) the account a record named earlier stays while it
        is active.
        """
        manual = stored is not None and stored.billing_method == BILLING_METHOD_MANUAL
        named = (
            stored.billing_account_id
            if keep_named and stored is not None and stored.billing_method == BILLING_METHOD_RECORD
            else None
        )
        request = BillingRequest(
            user_id=user_id,
            tool_slug=values["tool_slug"],
            provider=values["provider"],
            at=priced_at_for(values["usage_date"], values["started_at"]),
            route=values.get("route"),
            requested_cost_type=requested,
            account_slug=normalize_account_slug(account_slug) if account_slug else None,
            project_settings=project.settings if project is not None else None,
            has_project=project is not None,
            named_account_id=named,
            manual=manual,
            manual_account_id=stored.billing_account_id if manual and stored is not None else None,
            manual_payer=stored.payer if manual and stored is not None else PAYER_UNKNOWN,
        )
        return await _billing_resolver.resolve(session, request, lookups=lookups)

    @staticmethod
    def _entry_values(entry: AiUsageEntry) -> dict[str, Any]:
        """The usage values of a stored entry that billing resolution reads."""
        return {
            "tool_slug": entry.tool_slug,
            "provider": entry.provider,
            "usage_date": entry.usage_date,
            "started_at": entry.started_at,
            "route": entry.route,
        }

    async def apply_costs(self, session: AsyncSession, entry: AiUsageEntry) -> None:
        """Price *entry* at its ``priced_at`` with the prices valid then, and store the snapshot.

        Uses the stored cost type and subscription. The price row comes from
        ``AiModelPriceService.resolve`` (admin before seed, never the latest
        price); a local model's row prices the marginal cost and its baseline
        model, resolved at the same instant, the API equivalent.
        """
        from specivo.services.currency_service import CurrencyService

        priced_at = priced_at_for(entry.usage_date, entry.started_at)
        resolved = await _prices.resolve(session, entry.model, priced_at, provider=entry.provider)
        price_row: AiModelPrice | None = resolved.price if resolved is not None else None
        baseline: AiModelPrice | None = None
        if price_row is not None and price_row.is_local and price_row.baseline_model:
            baseline_resolved = await _prices.resolve(session, price_row.baseline_model, priced_at)
            baseline = baseline_resolved.price if baseline_resolved is not None else None
        subscription_currency: str | None = None
        if entry.subscription_id is not None:
            subscription = await session.get(AiSubscription, entry.subscription_id)
            subscription_currency = subscription.currency_code if subscription is not None else None
        costs = compute_costs(
            CostInputs(
                cost_type=entry.cost_type,
                tokens=TokenCounts.from_mapping(entry.tokens()),
                long_context=token_counts(entry.long_context),
                price=price_row.to_price() if price_row is not None else None,
                is_local_price=bool(price_row is not None and price_row.is_local),
                baseline_price=baseline.to_price() if baseline is not None else None,
                reported_cost=entry.reported_cost,
                reported_by_person=entry.source == "manual",
                subscription_currency=subscription_currency,
                zero_currency=await CurrencyService().get_instance_reporting_currency(session),
            )
        )
        entry.priced_at = priced_at
        entry.price_id = price_row.id if price_row is not None else None
        entry.marginal_amount = costs.marginal.amount if costs.marginal is not None else None
        entry.marginal_currency = costs.marginal.currency if costs.marginal is not None else None
        entry.api_equivalent_amount = costs.api_equivalent.amount if costs.api_equivalent is not None else None
        entry.api_equivalent_currency = costs.api_equivalent.currency if costs.api_equivalent is not None else None
        entry.cost_basis = costs.cost_basis

    # -- writes ----------------------------------------------------------------------

    async def log(
        self,
        session: AsyncSession,
        actor: User,
        data: AiUsageInput,
        *,
        target: User | None = None,
        source: str = "manual",
        api_key_id: int | None = None,
        request: Request | None = None,
    ) -> AiUsageEntry:
        """Log one entry written by a person or a client (``manual``, ``api``, ``mcp``), in *target*'s name.

        The entry of :meth:`log_with_status`, for callers that do not need to
        tell a first write from a replay.
        """
        result = await self.log_with_status(
            session, actor, data, target=target, source=source, api_key_id=api_key_id, request=request
        )
        return result.entry

    async def log_with_status(
        self,
        session: AsyncSession,
        actor: User,
        data: AiUsageInput,
        *,
        target: User | None = None,
        source: str = "manual",
        api_key_id: int | None = None,
        request: Request | None = None,
    ) -> UpsertResult:
        """Log one entry written by a person or a client (``manual``, ``api``, ``mcp``), in *target*'s name.

        *target* defaults to the actor. With an ``idempotency_key`` the entry
        is the bucket ``(target, key)`` and goes through :meth:`upsert`, so a
        client retrying after a timeout never counts twice: ``created``, then
        ``updated`` (totals replaced, ``revision + 1``) or ``unchanged``. The
        entry keeps its source and stays editable by people. Without a key
        every call inserts a new entry (``created``). Reporter and import
        entries go through :meth:`upsert` directly. Audited when the target is
        someone else.
        """
        if source in LOCKED_SOURCES:
            raise _invalid("Reporter and import entries are written with upsert", "source")
        _refuse_system_key(data.idempotency_key)
        target = target or actor
        if (data.idempotency_key or "").strip():
            return await self.upsert(
                session, actor, data, target=target, source=source, api_key_id=api_key_id, request=request
            )
        values = await self._validated(session, data, source=source)
        project = await self._project(session, data.project_id)
        await self.require_can_log(session, actor, target, project, data.issue_id, request=request)
        entry, billing = await self._insert(session, actor, target, data, values, source, api_key_id, request, project)
        return UpsertResult(entry, "created", billing.slug_unknown)

    async def upsert(
        self,
        session: AsyncSession,
        actor: User,
        data: AiUsageInput,
        *,
        target: User | None = None,
        source: str = "reporter",
        api_key_id: int | None = None,
        request: Request | None = None,
        reattribute: bool = False,
    ) -> UpsertResult:
        """Create or replace the bucket ``(target, idempotency_key)`` with the totals sent.

        - Identical content: ``unchanged``, nothing written.
        - Otherwise the usage, tokens, context and costs are replaced, the
          entry re-priced at its ``priced_at`` and ``revision`` bumped. The
          project and issue are taken from the record only while the entry is
          unassigned: an attributed entry (by the reporter or a person) keeps
          its attribution, unless *reattribute* says the ingest decided to
          refine or replace it (never for an entry a person moved, whose
          ``attribution_method`` is ``manual``). Comments and the exclusion
          are never touched.
        - An existing entry is authorized against its stored project and user
          (see ``_replace``); a record naming another project than the stored
          one is 409 ``ai_usage_attribution_conflict``.
        - A key the target holds from another reporter: 409 ``key_conflict``.
        """
        target = target or actor
        if not (data.idempotency_key or "").strip():
            raise _invalid("An idempotency key is required", "idempotency_key")
        _refuse_system_key(data.idempotency_key)
        values = await self._validated(session, data, source=source)
        project = await self._project(session, data.project_id)
        existing = await self._by_key(session, target.id, values["idempotency_key"])
        if existing is None:
            await self.require_can_log(session, actor, target, project, data.issue_id, request=request)
            savepoint = await session.begin_nested()
            try:
                entry, billing = await self._insert(
                    session, actor, target, data, values, source, api_key_id, request, project
                )
            except IntegrityError:
                await savepoint.rollback()
                existing = await self._by_key(session, target.id, values["idempotency_key"])
                if existing is None:
                    raise
            else:
                if savepoint.is_active:
                    await savepoint.commit()
                return UpsertResult(entry, "created", billing.slug_unknown)
        return await self._replace(
            session, actor, target, existing, data, values, project, request, reattribute=reattribute
        )

    async def record_system_usage(self, session: AsyncSession, user: User, data: AiUsageInput) -> AiUsageEntry:
        """Add the usage of calls Specivo itself made (concept extraction) to *user*'s bucket ``data.idempotency_key``.

        No permission is checked: the caller is a background job of a feature
        the project enabled, and *user* is who enabled it (whose usage it is).
        The entry is a ``reporter`` entry, so its tokens are locked like a
        reporter's. A new bucket is inserted; an existing one gets the tokens
        and requests of *data* added and is priced again.
        """
        if not (data.idempotency_key or "").strip().startswith(SYSTEM_KEY_PREFIX):
            raise _invalid(f"A system usage key starts with {SYSTEM_KEY_PREFIX!r}", "idempotency_key")
        values = await self._validated(session, data, source="reporter")
        project = await self._project(session, data.project_id)
        existing = await self._by_key(session, user.id, values["idempotency_key"])
        if existing is not None and (
            existing.source != "reporter"
            or existing.reporter_api_key_id is not None
            or existing.tool_slug != values["tool_slug"]
            or existing.model != values["model"]
            or existing.project_id != data.project_id
        ):
            # Only an entry this method wrote is ever added to; anything else is refused, never merged.
            raise _invalid("The system usage bucket holds another entry", "idempotency_key")
        if existing is None:
            entry, _billing = await self._insert(session, user, user, data, values, "reporter", None, None, project)
            return entry
        for token_class in ("input", "output"):
            setattr(existing, token_class, getattr(existing, token_class) + int(values.get(token_class) or 0))
        existing.request_count += int(values.get("request_count") or 0)
        if values.get("ended_at") is not None:
            existing.ended_at = values["ended_at"]
        existing.revision += 1
        await self.apply_costs(session, existing)
        await session.flush()
        return existing

    async def _by_key(self, session: AsyncSession, user_id: int, key: str) -> AiUsageEntry | None:
        stmt = (
            select(AiUsageEntry)
            .where(AiUsageEntry.user_id == user_id, AiUsageEntry.idempotency_key == key)
            .with_for_update()
        )
        return (await session.execute(stmt)).scalar_one_or_none()

    async def _insert(
        self,
        session: AsyncSession,
        actor: User,
        target: User,
        data: AiUsageInput,
        values: dict[str, Any],
        source: str,
        api_key_id: int | None,
        request: Request | None,
        project: Project | None,
    ) -> tuple[AiUsageEntry, BillingResolution]:
        billing = await self._billing(
            session,
            user_id=target.id,
            values=values,
            requested=data.cost_type,
            project=project,
            account_slug=data.billing_account,
        )
        entry = AiUsageEntry(
            **values,
            **billing.columns(),
            project_id=data.project_id,
            issue_id=data.issue_id,
            user_id=target.id,
            reporter_user_id=actor.id,
            reporter_api_key_id=api_key_id,
            source=source,
            requested_cost_type=data.cost_type,
            revision=1,
        )
        await self.apply_costs(session, entry)
        session.add(entry)
        await session.flush()
        queue_rebuild(session, entry.user_id, entry.external_session_id)
        if target.id != actor.id:
            details = await self._details(session, entry, target)
            details["reporter_api_key_id"] = api_key_id
            await self._audit(session, AuditEvent.AI_USAGE_LOGGED_FOR_OTHER, actor, entry, details, request)
        return entry, billing

    async def _replace(
        self,
        session: AsyncSession,
        actor: User,
        target: User,
        entry: AiUsageEntry,
        data: AiUsageInput,
        values: dict[str, Any],
        project: Project | None,
        request: Request | None,
        *,
        reattribute: bool = False,
    ) -> UpsertResult:
        """Replace the totals of an existing bucket; authorized against the **stored** entry.

        The gate is ``require_can_log`` in the entry's own project and its
        user's name, so a replay cannot rewrite an entry in a project where
        the actor may not log. A record naming a project while the entry is
        unassigned attributes it, after the same check in that project. A
        record naming another project than the one the entry has is refused
        (409 ``ai_usage_attribution_conflict``): reporters never move entries,
        people do (``update``). A record without a project leaves the stored
        attribution as it is. An update by someone other than the entry's user
        is audited like logging in their name.

        With *reattribute* (the ingest's decision to refine a project-only
        entry or replace an inferred attribution), the record's project, issue
        and method replace the stored ones, after ``require_can_log`` in both
        the stored and the new project. An entry a person moved
        (``attribution_method`` ``manual``) is never reattributed or assigned.
        """
        if entry.reporter_user_id != actor.id:
            raise AppError(
                code="key_conflict",
                message="This idempotency key belongs to an entry another account reported",
                status_code=409,
                field="idempotency_key",
            )
        manual = entry.attribution_method == MANUAL_ATTRIBUTION
        moves = reattribute and not manual and project is not None and entry.project_id is not None
        assigns = (entry.project_id is None and project is not None and not manual) or moves
        if not moves and project is not None and entry.project_id is not None and project.id != entry.project_id:
            raise AppError(
                code="ai_usage_attribution_conflict",
                message="This entry belongs to another project; send it without a project, or move it by hand",
                status_code=409,
                field="project_id",
            )
        if moves:
            stored = await self._project(session, entry.project_id)
            await self.require_can_log(session, actor, target, stored, None, request=request)
        if assigns:
            await self.require_can_log(session, actor, target, project, data.issue_id, request=request)
            final_project = project
        else:
            stored = await self._project(session, entry.project_id)
            await self.require_can_log(session, actor, target, stored, None, request=request)
            # An agent's person must also still see the stored issue, as for an edit (``ai_usage_edit``).
            await ai_usage_write_guard.ai_usage_log(session, actor, target, entry.project_id, entry.issue_id)
            final_project = stored

        billing = await self._billing(
            session,
            user_id=entry.user_id,
            values=values,
            requested=data.cost_type,
            project=final_project,
            account_slug=data.billing_account,
            stored=entry,
        )
        incoming = {k: v for k, v in values.items() if k not in ("comments", "attribution_method", "idempotency_key")}
        incoming |= billing.columns()
        incoming["requested_cost_type"] = data.cost_type
        if assigns:
            incoming["project_id"] = data.project_id
            incoming["issue_id"] = data.issue_id
            incoming["attribution_method"] = values["attribution_method"]
        changed = {name: value for name, value in incoming.items() if getattr(entry, name) != value}
        if not changed:
            return UpsertResult(entry, "unchanged", billing.slug_unknown)
        # A resend may name another client session: the one the entry leaves is rebuilt too.
        queue_rebuild(session, entry.user_id, entry.external_session_id)
        for name, value in changed.items():
            setattr(entry, name, value)
        await self.apply_costs(session, entry)
        entry.revision += 1
        await session.flush()
        queue_rebuild(session, entry.user_id, entry.external_session_id)
        if actor.id != entry.user_id:
            details = await self._details(session, entry, target)
            details["reporter_api_key_id"] = entry.reporter_api_key_id
            details["status"] = "updated"
            details["revision"] = entry.revision
            await self._audit(session, AuditEvent.AI_USAGE_LOGGED_FOR_OTHER, actor, entry, details, request)
        return UpsertResult(entry, "updated", billing.slug_unknown)

    async def update(  # noqa: C901, PLR0912
        self,
        session: AsyncSession,
        actor: User,
        entry: AiUsageEntry,
        changes: Mapping[str, Any],
        *,
        request: Request | None = None,
    ) -> AiUsageEntry:
        """Change an entry; see ``can_edit`` for who may, and the module docstring for what.

        *changes* maps field names (``project_id``, ``issue_id``, ``comments``,
        and for manual, API and MCP entries the fields of :class:`AiUsageInput`)
        to new values; :data:`BILLING_OVERRIDE` sets (a :class:`BillingOverride`)
        or clears (``None``) the billing override, on every entry. A locked
        field on a reporter or import entry is a 422 ``ai_usage_field_locked``.
        Audited when the actor is not the entry's user; a changed billing
        override always (``ai_usage_billing_overridden``). An agent working for
        a person also needs that person's right (``ai_usage_write_guard.ai_usage_edit``).
        """
        if not await self.can_edit(session, actor, entry):
            raise PermissionDeniedError("You do not have permission to edit this AI usage entry")
        await ai_usage_write_guard.ai_usage_edit(session, actor, entry)
        unknown = set(changes) - ATTRIBUTION_FIELDS - USAGE_FIELDS - {BILLING_OVERRIDE}
        if unknown:
            raise _invalid(f"Unknown fields: {', '.join(sorted(unknown))}", sorted(unknown)[0])
        if entry.is_locked:
            locked = sorted(set(changes) & USAGE_FIELDS)
            if locked:
                raise _invalid(
                    "Reported usage keeps its tokens, model and tool; only the project, the issue and the comments "
                    "can change",
                    locked[0],
                    "ai_usage_field_locked",
                )

        override = await self._checked_override(session, actor, entry, changes.get(BILLING_OVERRIDE))
        # Setting an override, or clearing one that is set (clearing none changes nothing).
        overrides = BILLING_OVERRIDE in changes and (
            override is not None or entry.billing_method == BILLING_METHOD_MANUAL
        )

        before = self._editable_state(entry)
        # The client session it leaves (when its id changes) and the one it is in are rebuilt after commit.
        queue_rebuild(session, entry.user_id, entry.external_session_id)
        project_id = changes.get("project_id", entry.project_id)
        issue_id = changes.get("issue_id", entry.issue_id if project_id == entry.project_id else None)
        if "project_id" in changes or "issue_id" in changes:
            await self._require_can_move(session, actor, entry, project_id, issue_id, request=request)
            if (project_id, issue_id) != (entry.project_id, entry.issue_id):
                # A person moved it: replays of the bucket never change it again.
                entry.project_id = project_id
                entry.issue_id = issue_id
                entry.attribution_method = MANUAL_ATTRIBUTION
        if "comments" in changes:
            entry.comments = self._text(changes["comments"], "comments", COMMENTS_MAX_LENGTH)

        usage_changes = set(changes) & USAGE_FIELDS
        if usage_changes:
            data = self._input_of(entry)
            for name in usage_changes:
                setattr(data, name, changes[name])
            values = await self._validated(session, data, source=entry.source)
            for name in (
                "tool_slug",
                "provider",
                "model",
                "usage_date",
                "started_at",
                "ended_at",
                "request_count",
                *TOKEN_CLASSES,
                "long_context",
                "reported_cost_amount",
                "reported_cost_currency",
                "external_session_id",
                "git_branch",
                "repo_hint",
            ):
                setattr(entry, name, values[name])

        if overrides:
            self._apply_override(entry, override)

        reprice = bool(usage_changes & _COST_FIELDS)
        if reprice or overrides or entry.project_id != before["project_id"]:
            # The billing follows the usage, the project (its payer default) and a person's override.
            requested = changes.get("cost_type", entry.requested_cost_type)
            if requested is not None and requested not in AI_USAGE_COST_TYPES:
                raise _invalid(f"cost_type must be one of {', '.join(AI_USAGE_COST_TYPES)}", "cost_type")
            billing = await self._billing(
                session,
                user_id=entry.user_id,
                values=self._entry_values(entry),
                requested=requested,
                project=await self._project(session, entry.project_id),
                stored=entry,
                keep_named=True,
            )
            if self._set_billing(entry, billing, requested) or reprice:
                await self.apply_costs(session, entry)

        after = self._editable_state(entry)
        if entry.external_session_id != before["external_session_id"]:
            queue_rebuild(session, entry.user_id, entry.external_session_id)
        diff = {name: {"old": before[name], "new": after[name]} for name in before if before[name] != after[name]}
        if not diff:
            return entry
        if "comments" in diff:
            diff["comments"] = {"changed": True}
        entry.revision += 1
        await session.flush()
        target: User | None = None
        if overrides and any(name in diff for name in ("billing_method", "billing_account_id", "payer")):
            # The override goes to its own event; the generic one keeps what else changed.
            billing_diff = {name: diff.pop(name) for name in _BILLING_STATE if name in diff}
            target = await session.get(User, entry.user_id)
            await self._audit_override(session, actor, entry, target, billing_diff, before, request)
        if actor.id != entry.user_id and diff:
            target = target or await session.get(User, entry.user_id)
            details = await self._details(session, entry, target)
            details["changes"] = diff
            await self._audit(session, AuditEvent.AI_USAGE_UPDATED_BY_OTHER, actor, entry, details, request)
        return entry

    async def _checked_override(
        self, session: AsyncSession, actor: User, entry: AiUsageEntry, override: BillingOverride | None
    ) -> tuple[AiBillingAccount | None, str] | None:
        """The account and payer *override* sets on *entry*, or ``None`` to clear; a 422 when it is not usable.

        The account must be one the entry's user may use (their own or an
        instance account), active (the entry's current account may stay), and
        one *actor* may see (a manager cannot pick a person's private account).
        One answer for unknown, foreign, invisible and inactive accounts. An
        agent working for a person sees what that person sees as well
        (``ai_usage_write_guard.ai_usage_sees_account``).
        """
        if override is None or override.is_clear:
            return None
        if override.payer is not None and override.payer not in ACCOUNT_PAYERS:
            raise _invalid(f"payer must be one of {', '.join(ACCOUNT_PAYERS)}", "payer")
        if override.account_id is None and override.account_slug is None:
            return None, override.payer or PAYER_UNKNOWN
        account = await self._override_account(session, actor, entry, override)
        if override.payer is not None and override.payer != account.payer:
            raise _invalid("The payer of an entry with a billing account is the account's payer", "payer")
        return account, account.payer

    @staticmethod
    async def _override_account(
        session: AsyncSession, actor: User, entry: AiUsageEntry, override: BillingOverride
    ) -> AiBillingAccount:
        """The account *override* names (by id, else by slug), checked as ``_checked_override`` says; else a 422.

        A slug names the entry user's own account first, then an instance
        account; a match the actor may not use is skipped, so a personal
        account never hides an instance account of the same slug.
        """
        if override.account_id is not None:
            account = await session.get(AiBillingAccount, override.account_id)
            candidates = [account] if account is not None else []
        else:
            candidates = await AiBillingAccountService().slug_matches(
                session, override.account_slug or "", user_id=entry.user_id
            )
        for account in candidates:
            if (
                account.owner_user_id in (None, entry.user_id)
                and (account.is_active or account.id == entry.billing_account_id)
                and ai_usage_write_guard.ai_usage_sees_account(actor, account)
            ):
                return account
        raise _invalid(
            "Choose an active billing account of the entry's user or of the instance",
            "billing_account",
            "ai_usage_billing_account_unknown",
        )

    @staticmethod
    def _apply_override(entry: AiUsageEntry, override: tuple[AiBillingAccount | None, str] | None) -> None:
        """Store a checked override on *entry*, or mark a cleared one for resolution by the other rules."""
        if override is not None:
            account, payer = override
            entry.billing_method = BILLING_METHOD_MANUAL
            entry.billing_account_id = account.id if account is not None else None
            entry.payer = payer
        elif entry.billing_method == BILLING_METHOD_MANUAL:
            entry.billing_method = BILLING_METHOD_NONE

    async def _audit_override(
        self,
        session: AsyncSession,
        actor: User,
        entry: AiUsageEntry,
        target: User | None,
        billing_diff: dict[str, Any],
        before: Mapping[str, Any],
        request: Request | None,
    ) -> None:
        details = await self._details(session, entry, target)
        details["override"] = "set" if entry.billing_method == BILLING_METHOD_MANUAL else "cleared"
        details["changes"] = billing_diff
        details["billing_account"] = await self._account_slugs(
            session, before["billing_account_id"], entry.billing_account_id
        )
        await self._audit(session, AuditEvent.AI_USAGE_BILLING_OVERRIDDEN, actor, entry, details, request)

    @staticmethod
    async def _account_slugs(session: AsyncSession, old_id: int | None, new_id: int | None) -> dict[str, str | None]:
        """The slugs of the accounts an override replaced and set, for its audit event."""
        slugs: dict[str, str | None] = {}
        for name, account_id in (("old", old_id), ("new", new_id)):
            account = await session.get(AiBillingAccount, account_id) if account_id is not None else None
            slugs[name] = account.slug if account is not None else None
        return slugs

    async def _require_can_move(
        self,
        session: AsyncSession,
        actor: User,
        entry: AiUsageEntry,
        project_id: int | None,
        issue_id: int | None,
        *,
        request: Request | None = None,
    ) -> None:
        """Raise unless *actor* may set the entry's project to *project_id* and its issue to *issue_id*.

        Moving to another project (or making the entry unassigned) is checked
        exactly like logging the entry there in its user's name
        (``require_can_log``): ``log_ai_usage`` for one's own entry,
        ``log_ai_usage_for_others`` plus an active membership of the entry's
        user for someone else's, administrators only for someone else's
        unassigned usage. Within the same project only the issue is checked.
        An agent working for a person also needs that person's right to log
        it there (``ai_usage_write_guard.ai_usage_log``, run by ``require_can_log``)
        or to see the new issue (``ai_usage_write_guard.ai_usage_move``).
        """
        await self._require_actor_can_move(session, actor, entry, project_id, issue_id, request=request)
        await ai_usage_write_guard.ai_usage_move(session, actor, entry, project_id, issue_id)

    async def _require_actor_can_move(
        self,
        session: AsyncSession,
        actor: User,
        entry: AiUsageEntry,
        project_id: int | None,
        issue_id: int | None,
        *,
        request: Request | None = None,
    ) -> None:
        """The actor's own rule of :meth:`_require_can_move`."""
        from specivo.services.issue_service import IssueService
        from specivo.services.project_service import ProjectService

        project = await self._project(session, project_id)
        if project_id != entry.project_id:
            target = await session.get(User, entry.user_id)
            if target is None:
                raise NotFoundError(f"User {entry.user_id} not found")
            await self.require_can_log(session, actor, target, project, issue_id, request=request)
            return
        if project is None:
            if issue_id is not None:
                raise ValidationError(message="An issue needs its project", field="issue_id")
            return
        await ProjectService().require_project_access(session, project, actor)
        if issue_id is not None:
            issue = await IssueService().get_by_id(session, issue_id, user=actor)
            if issue.project_id != project.id:
                raise ValidationError(message="The issue belongs to another project", field="issue_id")

    @staticmethod
    def _input_of(entry: AiUsageEntry) -> AiUsageInput:
        return AiUsageInput(
            tool=entry.tool_slug,
            model=entry.model,
            usage_date=entry.usage_date,
            provider=entry.provider,
            tokens=entry.tokens(),
            long_context=entry.long_context,
            started_at=entry.started_at,
            ended_at=entry.ended_at,
            request_count=entry.request_count,
            cost_type=entry.cost_type,
            reported_cost=entry.reported_cost,
            project_id=entry.project_id,
            issue_id=entry.issue_id,
            attribution_method=entry.attribution_method,
            external_session_id=entry.external_session_id,
            git_branch=entry.git_branch,
            repo_hint=entry.repo_hint,
            client_name=entry.client_name,
            client_version=entry.client_version,
            comments=entry.comments,
            idempotency_key=entry.idempotency_key,
            route=entry.route,
            parent_session_id=entry.parent_session_id,
            unattended=entry.unattended,
            profile=entry.profile,
        )

    @staticmethod
    def _editable_state(entry: AiUsageEntry) -> dict[str, Any]:
        reported = entry.reported_cost
        return {
            "project_id": entry.project_id,
            "issue_id": entry.issue_id,
            "comments": entry.comments,
            "tool": entry.tool_slug,
            "provider": entry.provider,
            "model": entry.model,
            "usage_date": _iso(entry.usage_date),
            "started_at": _iso(entry.started_at),
            "ended_at": _iso(entry.ended_at),
            "request_count": entry.request_count,
            "tokens": entry.tokens(),
            "long_context": entry.long_context,
            "cost_type": entry.cost_type,
            "reported_cost": (
                {"amount": format_decimal_plain(reported.amount), "currency": reported.currency} if reported else None
            ),
            "external_session_id": entry.external_session_id,
            "git_branch": entry.git_branch,
            "repo_hint": entry.repo_hint,
            "payer": entry.payer,
            "billing_account_id": entry.billing_account_id,
            "billing_method": entry.billing_method,
        }

    @staticmethod
    def _set_billing(entry: AiUsageEntry, billing: BillingResolution, requested: str | None) -> bool:
        """Store *billing* on *entry*; whether its cost type or subscription changed (so it needs re-pricing)."""
        cost_changed = (entry.cost_type, entry.subscription_id) != (billing.cost_type, billing.subscription_id)
        for name, value in billing.columns().items():
            setattr(entry, name, value)
        entry.requested_cost_type = requested
        return cost_changed

    async def set_excluded(
        self,
        session: AsyncSession,
        actor: User,
        entry: AiUsageEntry,
        excluded: bool,
        *,
        request: Request | None = None,
    ) -> AiUsageEntry:
        """Exclude *entry* from reports (or include it again); audited. Later upserts keep the exclusion.

        Whoever may edit it (``can_edit``); an agent working for a person also
        needs that person's right (``ai_usage_write_guard.ai_usage_edit``).
        """
        if not await self.can_edit(session, actor, entry):
            raise PermissionDeniedError("You do not have permission to change this AI usage entry")
        await ai_usage_write_guard.ai_usage_edit(session, actor, entry)
        if excluded == entry.is_excluded:
            return entry
        entry.excluded_at = utcnow() if excluded else None
        entry.excluded_by_id = actor.id if excluded else None
        await session.flush()
        queue_rebuild(session, entry.user_id, entry.external_session_id)
        target = await session.get(User, entry.user_id)
        event = AuditEvent.AI_USAGE_EXCLUDED if excluded else AuditEvent.AI_USAGE_INCLUDED
        await self._audit(session, event, actor, entry, await self._details(session, entry, target), request)
        return entry

    async def delete(
        self, session: AsyncSession, actor: User, entry: AiUsageEntry, *, request: Request | None = None
    ) -> None:
        """Delete *entry*; audited.

        Manual, API and MCP entries: whoever may edit them. Reporter and import
        entries: administrators only (everyone else excludes them). An agent
        working for a person also needs that person's right
        (``ai_usage_write_guard.ai_usage_edit``).
        """
        if entry.is_locked:
            if not self.can_delete_locked(actor, entry):
                raise PermissionDeniedError("Reported AI usage cannot be deleted; exclude it instead")
        elif not await self.can_edit(session, actor, entry):
            raise PermissionDeniedError("You do not have permission to delete this AI usage entry")
        await ai_usage_write_guard.ai_usage_edit(session, actor, entry)
        target = await session.get(User, entry.user_id)
        details = await self._details(session, entry, target)
        details["tokens"] = entry.tokens()
        details["long_context"] = entry.long_context
        details["cost_type"] = entry.cost_type
        await session.delete(entry)
        await session.flush()
        queue_rebuild(session, entry.user_id, entry.external_session_id)
        await self._audit(session, AuditEvent.AI_USAGE_DELETED, actor, entry, details, request)

    # -- REST and MCP surfaces ------------------------------------------------------

    async def create_for(
        self,
        session: AsyncSession,
        actor: User,
        data: AiUsageInput,
        *,
        project: Project | None,
        on_behalf_of: str | None = None,
        source: str = "manual",
        api_key_id: int | None = None,
        request: Request | None = None,
    ) -> UpsertResult:
        """Log *data* in *project* (None: unassigned), in the name of the login *on_behalf_of* or the actor's.

        The login is resolved by :meth:`resolve_target`, so whoever may not log
        for others there gets the same refusal for every login. With an
        ``idempotency_key`` the result says whether the bucket was ``created``,
        ``updated`` or left ``unchanged`` (see :meth:`log_with_status`).
        """
        target = await self.resolve_target(session, actor, on_behalf_of, project)
        data.project_id = project.id if project is not None else None
        if data.project_id is None:
            data.attribution_method = "none"
        return await self.log_with_status(
            session, actor, data, target=target, source=source, api_key_id=api_key_id, request=request
        )

    async def project_id_for_key(self, session: AsyncSession, actor: User, key: str | None) -> int | None:
        """The id of the project *key* the actor can reach (404 otherwise); None for no key (unassigned)."""
        from specivo.services.project_service import ProjectService

        if key is None or not key.strip():
            return None
        project = await ProjectService().get_readable_by_key(session, key.strip().upper(), actor)
        return project.id

    async def references(self, session: AsyncSession, viewer: User, entries: list[AiUsageEntry]) -> EntryReferences:
        """The users, project keys, issue keys and billing accounts *entries* name, in up to five queries.

        Issues and billing accounts *viewer* cannot see are left out. Key names
        are loaded only for entries reported for someone else.
        """
        from specivo.models.auth import ApiKey
        from specivo.services.issue_service import IssueService

        user_ids = {e.user_id for e in entries} | {e.reporter_user_id for e in entries}
        project_ids = {e.project_id for e in entries if e.project_id is not None}
        issue_ids = {e.issue_id for e in entries if e.issue_id is not None}
        key_ids = {
            e.reporter_api_key_id
            for e in entries
            if e.reporter_api_key_id is not None and e.reporter_user_id != e.user_id
        }
        refs = EntryReferences()
        if key_ids:
            rows_k = await session.execute(select(ApiKey.id, ApiKey.name).where(ApiKey.id.in_(key_ids)))
            refs.key_names = {kid: name for kid, name in rows_k.all()}
        if user_ids:
            rows = (await session.execute(select(User).where(id_in(User.id, user_ids)))).scalars().all()
            refs.users = {u.id: u for u in rows}
        if project_ids:
            rows_p = await session.execute(
                select(Project.id, Project.key).where(id_in(Project.id, project_ids), Project.deleting_at.is_(None))
            )
            refs.project_keys = {pid: key for pid, key in rows_p.all()}
        if issue_ids:
            stmt = select(Issue.id, Issue.project_key, Issue.sequence_number).where(id_in(Issue.id, issue_ids))
            clause = await IssueService().visible_issues_clause(session, viewer)
            if clause is not None:
                stmt = stmt.where(clause)
            refs.issue_keys = {iid: f"{key}-{number}" for iid, key, number in (await session.execute(stmt)).all()}
        account_ids = {e.billing_account_id for e in entries if e.billing_account_id is not None}
        if account_ids:
            rows_a = await session.execute(select(AiBillingAccount).where(AiBillingAccount.id.in_(account_ids)))
            refs.accounts = {a.id: a for a in rows_a.scalars().all() if AiBillingAccountService.can_view(viewer, a)}
        return refs

    # -- range recompute ------------------------------------------------------------

    async def model_names(self, session: AsyncSession, provider: str | None, model: str) -> list[str]:
        """The normalised *model*, its spelling variants and every alias its price rows carry.

        Entries keep the spelling they were reported with, so a filter for
        ``claude-sonnet-4-6`` also finds entries logged as ``claude-sonnet-4.6``.
        """
        provider_slug = normalize_provider(provider) if provider else None
        name = model_name_for(model, provider_slug or "")
        variants = model_name_variants(name) if name else ()
        names = {name, *variants}
        stmt = select(AiModelPrice.aliases).where(AiModelPrice.model.in_(variants or (name,)))
        if provider_slug:
            stmt = stmt.where(AiModelPrice.provider == provider_slug)
        for (aliases,) in (await session.execute(stmt)).all():
            names.update(aliases or [])
        return sorted(n for n in names if n)

    async def _range_conditions(
        self,
        session: AsyncSession,
        start: datetime,
        end: datetime,
        provider: str | None,
        model: str | None,
    ) -> list[ColumnElement[bool]]:
        start = self._instant(start, "from") or start
        end = self._instant(end, "to") or end
        if end <= start:
            raise _invalid("The end of the range must be after its start", "to")
        conditions: list[ColumnElement[bool]] = [AiUsageEntry.priced_at >= start, AiUsageEntry.priced_at < end]
        provider_slug = normalize_provider(provider) if provider else None
        if provider and not provider_slug:
            raise _invalid("Enter a provider such as anthropic or openai", "provider")
        if provider_slug:
            conditions.append(AiUsageEntry.provider == provider_slug)
        if model and model.strip():
            conditions.append(AiUsageEntry.model.in_(await self.model_names(session, provider_slug, model)))
        return conditions

    async def count_in_range(
        self,
        session: AsyncSession,
        *,
        start: datetime,
        end: datetime,
        provider: str | None = None,
        model: str | None = None,
    ) -> int:
        """How many entries a recompute of this range would read."""
        conditions = await self._range_conditions(session, start, end, provider, model)
        return int(await session.scalar(select(func.count()).select_from(AiUsageEntry).where(*conditions)) or 0)

    async def recompute_range(
        self,
        session: AsyncSession,
        *,
        actor_id: int | None,
        start: datetime,
        end: datetime,
        provider: str | None = None,
        model: str | None = None,
        request: Request | None = None,
    ) -> RecomputeOutcome:
        """Re-price the entries whose ``priced_at`` lies in ``[start, end)``; one audit event.

        Each entry is resolved at its **own** ``priced_at`` (never the latest
        price), keeping its cost type and subscription. Entries whose costs
        change get ``revision`` bumped. *model* also matches the aliases of its
        price rows. Runs in batches by id; the caller commits.
        """
        conditions = await self._range_conditions(session, start, end, provider, model)
        before, after = _Totals(), _Totals()
        entries = changed = 0
        last_id = 0
        while True:
            batch = list(
                (
                    await session.execute(
                        select(AiUsageEntry)
                        .where(*conditions, AiUsageEntry.id > last_id)
                        .order_by(AiUsageEntry.id)
                        .limit(RECOMPUTE_BATCH)
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            if not batch:
                break
            for entry in batch:
                entries += 1
                before.add(entry)
                snapshot = _cost_snapshot(entry)
                await self.apply_costs(session, entry)
                if _cost_snapshot(entry) != snapshot:
                    entry.revision += 1
                    changed += 1
                after.add(entry)
            last_id = batch[-1].id
            await session.flush()
        outcome = RecomputeOutcome(entries, changed, before.as_details(), after.as_details())
        details: dict[str, Any] = {
            "provider": normalize_provider(provider) if provider else None,
            "models": await self.model_names(session, provider, model) if model and model.strip() else None,
            "from": _iso(start),
            "to": _iso(end),
            "entries": entries,
            "changed": changed,
            "before": outcome.before,
            "after": outcome.after,
        }
        try:
            await _audit.log_ai_usage_change(
                session, AuditEvent.AI_USAGE_COSTS_RECOMPUTED, user_id=actor_id, details=details, request=request
            )
        except Exception:
            logger.exception("Failed to write the %s audit event", AuditEvent.AI_USAGE_COSTS_RECOMPUTED)
        return outcome

    def queue_recompute(
        self,
        *,
        actor_id: int,
        start: datetime,
        end: datetime,
        provider: str | None = None,
        model: str | None = None,
    ) -> str:
        """Start the range recompute as a Celery task; returns the task id. 503 when the queue is down."""
        import uuid

        from specivo.tasks.ai_usage import recompute_ai_usage_costs

        task_id = str(uuid.uuid4())
        try:
            recompute_ai_usage_costs.apply_async(
                args=[actor_id, _iso(start), _iso(end), provider or None, model or None],
                task_id=task_id,
                retry=False,
            )
        except Exception as exc:
            raise AppError(
                code="queue_unavailable",
                message="Cannot start the recompute right now: the task queue is unavailable.",
                status_code=503,
            ) from exc
        return task_id

    # -- billing re-resolution --------------------------------------------------------

    async def rebill_for_account(
        self, session: AsyncSession, account: AiBillingAccount, *, actor_id: int | None, request: Request | None = None
    ) -> RecomputeOutcome:
        """Resolve again, and re-price, the entries a change of *account* may affect.

        Those that point at it, and those its route patterns could now take
        (entries with a route whose account no record named and no person
        set): for an instance account any user's, for a personal account its
        owner's (whose subscription coverage may change too).
        """
        movable = AiUsageEntry.billing_method.not_in((BILLING_METHOD_MANUAL, BILLING_METHOD_RECORD))
        if account.owner_user_id is None:
            others: ColumnElement[bool] = and_(AiUsageEntry.route.is_not(None), movable)
        else:
            others = and_(_billed_as(account.owner_user_id), movable)
        condition = or_(AiUsageEntry.billing_account_id == account.id, others)
        return await self._rebill(
            session, [condition], actor_id=actor_id, details={"billing_account_id": account.id}, request=request
        )

    async def rebill_for_project(
        self, session: AsyncSession, project: Project, *, actor_id: int | None, request: Request | None = None
    ) -> RecomputeOutcome:
        """Resolve again the entries of *project* whose payer came from its payer default (or from nothing)."""
        conditions = [
            AiUsageEntry.project_id == project.id,
            AiUsageEntry.billing_method.in_((BILLING_METHOD_PROJECT_DEFAULT, BILLING_METHOD_NONE)),
        ]
        return await self._rebill(
            session, conditions, actor_id=actor_id, details={"project_key": project.key}, request=request
        )

    async def rebill_for_agent(
        self, session: AsyncSession, agent_id: int, *, actor_id: int | None, request: Request | None = None
    ) -> RecomputeOutcome:
        """Resolve again, and re-price, every entry of agent *agent_id* after the person it works for changed."""
        return await self._rebill(
            session,
            [AiUsageEntry.user_id == agent_id],
            actor_id=actor_id,
            details={"target_user_id": agent_id, "reason": "works_for"},
            request=request,
        )

    async def rebill_for_member(
        self,
        session: AsyncSession,
        user_id: int,
        from_day: date,
        *,
        actor_id: int | None,
        request: Request | None = None,
    ) -> RecomputeOutcome:
        """Resolve again, and re-price, *user_id*'s entries from *from_day* on.

        After a company seat plan membership changed: the days it touches may
        now be covered by the plan, or no longer.
        """
        conditions = [_billed_as(user_id), AiUsageEntry.usage_date >= from_day]
        return await self._rebill(
            session,
            conditions,
            actor_id=actor_id,
            details={"target_user_id": user_id, "from": _iso(from_day)},
            request=request,
        )

    async def _rebill(
        self,
        session: AsyncSession,
        conditions: Sequence[ColumnElement[bool]],
        *,
        actor_id: int | None,
        details: dict[str, Any],
        request: Request | None,
    ) -> RecomputeOutcome:
        """Resolve the billing of the matching entries again from what was sent, like a price recompute.

        An entry whose cost type or subscription changes is re-priced at its
        own ``priced_at``; one whose billing changes at all gets ``revision``
        bumped. One audit event when something changed; the caller commits.
        """
        before, after = _Totals(), _Totals()
        lookups = BillingLookups()
        projects: dict[int, Project | None] = {}
        entries = changed = 0
        last_id = 0
        while True:
            batch = list(
                (
                    await session.execute(
                        select(AiUsageEntry)
                        .where(*conditions, AiUsageEntry.id > last_id)
                        .order_by(AiUsageEntry.id)
                        .limit(RECOMPUTE_BATCH)
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            if not batch:
                break
            for entry in batch:
                entries += 1
                before.add(entry)
                if entry.project_id is not None and entry.project_id not in projects:
                    projects[entry.project_id] = await session.get(Project, entry.project_id)
                billing = await self._billing(
                    session,
                    user_id=entry.user_id,
                    values=self._entry_values(entry),
                    requested=entry.requested_cost_type,
                    project=projects.get(entry.project_id) if entry.project_id is not None else None,
                    stored=entry,
                    keep_named=True,
                    lookups=lookups,
                )
                snapshot = (_billing_snapshot(entry), _cost_snapshot(entry))
                if self._set_billing(entry, billing, entry.requested_cost_type):
                    await self.apply_costs(session, entry)
                if (_billing_snapshot(entry), _cost_snapshot(entry)) != snapshot:
                    entry.revision += 1
                    changed += 1
                after.add(entry)
            last_id = batch[-1].id
            await session.flush()
        outcome = RecomputeOutcome(entries, changed, before.as_details(), after.as_details())
        if changed:
            try:
                await _audit.log_ai_usage_change(
                    session,
                    AuditEvent.AI_USAGE_COSTS_RECOMPUTED,
                    user_id=actor_id,
                    details={
                        **details,
                        "reason": "billing",
                        "entries": entries,
                        "changed": changed,
                        "before": outcome.before,
                        "after": outcome.after,
                    },
                    request=request,
                )
            except Exception:
                logger.exception("Failed to write the %s audit event", AuditEvent.AI_USAGE_COSTS_RECOMPUTED)
        return outcome

    # -- audit ----------------------------------------------------------------------

    async def _details(self, session: AsyncSession, entry: AiUsageEntry, target: User | None) -> dict[str, Any]:
        project_key: str | None = None
        if entry.project_id is not None:
            project = await session.get(Project, entry.project_id)
            project_key = project.key if project is not None else None
        issue_key: str | None = None
        if entry.issue_id is not None:
            issue = await session.get(Issue, entry.issue_id)
            issue_key = issue.display_key if issue is not None else None
        return {
            "entry_id": entry.id,
            "target_user_id": entry.user_id,
            "target_login": target.login if target is not None else None,
            "source": entry.source,
            "tool": entry.tool_slug,
            "provider": entry.provider,
            "model": entry.model,
            "usage_date": _iso(entry.usage_date),
            "project_key": project_key,
            "issue": issue_key,
        }

    async def _audit(
        self,
        session: AsyncSession,
        event: AuditEvent,
        actor: User,
        entry: AiUsageEntry,
        details: dict[str, Any],
        request: Request | None,
    ) -> None:
        # An audit write never breaks the change it records.
        try:
            await _audit.log_ai_usage_change(
                session,
                event,
                user_id=actor.id,
                details=details,
                resource_id=entry.id,
                project_id=entry.project_id,
                request=request,
            )
        except Exception:
            logger.exception("Failed to write the %s audit event", event)


def money_from(amount: object, currency: object) -> Money:
    """A ``Money`` from client values (amount as a decimal string), or a 422 on ``reported_cost``."""
    try:
        return Money(amount, str(currency).strip().upper())  # type: ignore[arg-type]
    except MoneyError, TypeError, ValueError:
        raise _invalid("reported_cost needs a decimal amount and a currency code", "reported_cost") from None
