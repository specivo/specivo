"""AI spend administration: subscriptions, billing accounts, reimbursement claims and budgets."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from specivo.mcp.ai_billing_account_tools import _ai_billing_accounts
from specivo.mcp.ai_reimbursement_claim_tools import _ai_reimbursement_claims
from specivo.mcp.ai_spend_budget_tools import _ai_spend_budgets
from specivo.mcp.ai_subscription_tools import SubscriptionPeriod, _ai_subscriptions
from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.untrusted import UserText


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_ai_subscriptions"],
    summary=(
        "Your flat-rate AI subscriptions (seats): op list, presets (plan keys and prices), add (periods), update, end, "
        "delete (prefer end). Admins: company seat plans (company=true) and members, add_member, end_member, "
        "remove_member. Needs an unlimited personal key."
    ),
    params={
        "op": "",
        "user": "Another person's login (admins) or the member's login.",
        "subscription_id": "The subscription or company plan ID.",
        "starts_on": "First day, YYYY-MM-DD.",
        "ends_on": "Last day, YYYY-MM-DD (update: '' reopens).",
        "periods": "add: [{plan_key or provider + plan_name, amount, currency, starts_on, ...}].",
        "provider": "",
        "plan_name": "",
        "billing_period": "month or year.",
        "notes": "",
        "seat_count": "update: a company plan's seats.",
        "tool_slugs": "update: [] = the provider's tools.",
        "amount": "update: e.g. '112.00'.",
        "tax_amount": "update: tax included in the gross fee; '' clears.",
        "plan_key": "update: a preset key or 'custom'.",
        "SubscriptionPeriod.plan_key": "A preset key (op='presets') or 'custom'.",
        "SubscriptionPeriod.provider": "Custom plan: e.g. anthropic.",
        "SubscriptionPeriod.plan_name": "",
        "SubscriptionPeriod.tool_slugs": "Default: the provider's tools.",
        "SubscriptionPeriod.amount": "Fee per period, tax included, e.g. '112.00'.",
        "SubscriptionPeriod.tax_amount": "Tax included in the gross fee, e.g. '12.00'.",
        "SubscriptionPeriod.billing_period": "month (default) or year.",
        "SubscriptionPeriod.starts_on": "First day, YYYY-MM-DD.",
        "SubscriptionPeriod.ends_on": "Last day, included; omit while it runs.",
        "SubscriptionPeriod.notes": "",
        "SubscriptionPeriod.seat_count": "Company plans: seats paid for.",
    },
    description=(
        "Manage the personal flat-rate AI subscriptions (Claude Pro/Max, ChatGPT Plus/Pro, Cursor, Copilot, "
        "Google AI) of the person behind your API key, e.g. registered from their invoices. Ops: list (your "
        "subscriptions; administrators may pass user, a login, for someone else's; active_on, offset, limit); "
        "presets (the plan presets with suggested US list prices, to map an invoice to a plan_key); add "
        "(periods: one or more periods in one call, each with plan_key, or a custom plan with provider and "
        "plan_name, plus amount, currency, billing_period, starts_on, ends_on, notes; all or nothing: when "
        "any period is invalid nothing is added and every problem is listed; administrators may pass user); "
        "update (subscription_id plus the fields to change; ends_on='' reopens it); end (subscription_id, "
        "ends_on, default today UTC); delete (subscription_id; prefer end: deleting removes the plan from "
        "past spend reports). One invoice period is one subscription period: register the amount actually "
        "charged, tax included, in its currency, and set ends_on on each period that was followed by "
        "another. Days are UTC and both ends count. Results show the plan, amount, dates and the tools "
        "covered, and warn when periods of one plan family (same provider and tools) overlap or leave a "
        "gap; warnings never refuse anything. Needs an unlimited personal API key: a project-limited key "
        "and a service account are refused. Changing needs self-service on (the default) unless you are an "
        "administrator. Company seat plans (administrators): list and add with company=true (each period with "
        "seat_count; the fee may be '0'); update, end and delete take a company plan's subscription_id; "
        "members (subscription_id) lists who holds a seat; add_member (subscription_id, user, starts_on default "
        "today, ends_on); end_member (subscription_id, member_id or user, ends_on default today: the months "
        "before keep their seat cost); remove_member (subscription_id, member_id: for mistakes only). Each "
        "member carries one seat's share of the fee; the employer pays it, so it is never reimbursable."
    ),
)
async def specivo_ai_subscriptions(  # noqa: PLR0913
    op: Annotated[
        Literal[
            "list", "presets", "add", "update", "end", "delete", "members", "add_member", "end_member", "remove_member"
        ],
        Field(
            description="One of: list, presets, add, update, end, delete, members, add_member, end_member, "
            "remove_member."
        ),
    ],
    user: Annotated[
        str | None,
        Field(
            description="list, add: another person's login (administrators only); add_member, end_member: the "
            "member's login."
        ),
    ] = None,
    periods: Annotated[
        list[SubscriptionPeriod] | None, Field(description="add: the periods to register (1-50).")
    ] = None,
    subscription_id: Annotated[
        int | None, Field(description="update, end, delete and the member ops: the subscription or company plan ID.")
    ] = None,
    company: Annotated[
        bool, Field(description="list, add: company seat plans instead of personal ones (administrators).")
    ] = False,
    seat_count: Annotated[int | None, Field(description="update: a company plan's number of seats.", ge=1)] = None,
    member_id: Annotated[int | None, Field(description="end_member, remove_member: the member ID.")] = None,
    plan_key: Annotated[str | None, Field(description="update: a preset key or 'custom'.")] = None,
    provider: Annotated[str | None, Field(description="update: the provider.")] = None,
    plan_name: Annotated[str | None, Field(description="update: the plan name.")] = None,
    tool_slugs: Annotated[
        list[str] | None, Field(description="update: the tools covered ([] = the tools of the provider).")
    ] = None,
    amount: Annotated[
        str | int | float | None, Field(description="update: the fee per period as a string, e.g. '112.00'.")
    ] = None,
    tax_amount: Annotated[
        str | None, Field(description="update: invoice tax in the fee currency. Empty clears it.")
    ] = None,
    currency: Annotated[str | None, Field(description="update: ISO currency code.")] = None,
    billing_period: Annotated[str | None, Field(description="update: month or year.")] = None,
    starts_on: Annotated[
        str | None, Field(description="update, add_member: first day, YYYY-MM-DD (add_member: default today UTC).")
    ] = None,
    ends_on: Annotated[
        str | None,
        Field(
            description="update, end, add_member, end_member: last day, YYYY-MM-DD (update: '' reopens; end, "
            "end_member: default today UTC)."
        ),
    ] = None,
    notes: Annotated[str | None, Field(description="update: new notes ('' clears them).")] = None,
    active_on: Annotated[str | None, Field(description="list: only subscriptions running on this UTC day.")] = None,
    offset: Annotated[int, Field(description="list: subscriptions to skip.", ge=0)] = 0,
    limit: Annotated[int, Field(description="list: max subscriptions (1-200).", ge=1, le=200)] = 50,
) -> str:
    changes = {
        "plan_key": plan_key,
        "provider": provider,
        "plan_name": plan_name,
        "tool_slugs": tool_slugs,
        "amount": amount,
        "tax_amount": tax_amount,
        "currency": currency,
        "billing_period": billing_period,
        "starts_on": starts_on,
        "ends_on": ends_on,
        "notes": notes,
        "seat_count": seat_count,
    }
    async with _get_session_and_user() as (session, caller):
        return await _ai_subscriptions(
            session,
            caller,
            op,
            user_login=user,
            periods=periods,
            subscription_id=subscription_id,
            changes=changes,
            ends_on=ends_on,
            starts_on=starts_on,
            active_on=active_on,
            company=company,
            member_id=member_id,
            offset=offset,
            limit=limit,
        )


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_ai_billing_accounts"],
    summary=(
        "AI billing accounts (gateway, subscription, api_key, local) and who pays (employer or employee): op list, "
        "create, update, deactivate (never deleted). owner='instance' for company accounts (admins). Needs an unlimited"
        " key."
    ),
    params={
        "op": "",
        "owner": "'instance' for company accounts, or a login (admins).",
        "reimburse_share": "0 to 1 as a string, e.g. '0.5'; '' clears.",
        "tax_recoverable_share": "Recoverable subscription tax share (0 to 1); '' restores the default.",
    },
    description=(
        "Manage AI billing accounts: what AI usage is paid through (a corporate gateway, a company plan, a "
        "personal subscription or API key, a local model) and who pays (employer or employee). Ops: list "
        "(the instance accounts and yours; owner='instance' for the company accounts only, or a login for "
        "someone else's, administrators only; include_inactive); create (slug, name, kind, payer, plus "
        "reimburse_share, route_patterns, tool_slugs, default_cost_type; owner='instance' creates a company "
        "account, administrators only; otherwise it is yours, or the named person's for administrators); "
        "update (account_id plus the fields to change; is_active=true switches an account on again; '' "
        "clears reimburse_share or default_cost_type); deactivate (account_id; accounts are never deleted). "
        "kind: gateway, subscription, api_key or local. payer: employer or employee. reimburse_share: 0 to 1 "
        "as a string such as '0.5', the part an employer pays back, employee-paid accounts only. "
        "route_patterns: case-insensitive patterns (* wildcard) over the route a reporter sends, e.g. a "
        "gateway's provider id. tool_slugs: the tools covered ([] = every tool). default_cost_type: "
        "subscription, api, local or free, used when a record gives none. Creating an account with route "
        "patterns, or changing its payer, patterns, tools, default cost type or state, re-resolves the "
        "usage it affects. Needs an unlimited API key. Changing your own needs AI subscription self-service "
        "on (the default) unless you are an administrator."
    ),
)
async def specivo_ai_billing_accounts(  # noqa: PLR0913
    op: Annotated[
        Literal["list", "create", "update", "deactivate"],
        Field(description="One of: list, create, update, deactivate."),
    ],
    owner: Annotated[
        str | None,
        Field(description="list, create: 'instance' for company accounts, or a login (administrators only)."),
    ] = None,
    account_id: Annotated[int | None, Field(description="update, deactivate: the account ID.")] = None,
    slug: Annotated[str | None, Field(description="create, update: what a reporter sends as billing_account.")] = None,
    name: Annotated[str | None, Field(description="create, update: display name.")] = None,
    kind: Annotated[str | None, Field(description="create, update: gateway, subscription, api_key or local.")] = None,
    payer: Annotated[str | None, Field(description="create, update: employer or employee.")] = None,
    reimburse_share: Annotated[
        str | int | float | None, Field(description="create, update: 0 to 1 as a string, e.g. '0.5'; '' clears.")
    ] = None,
    tax_recoverable_share: Annotated[
        str | None, Field(description="Recoverable subscription tax share, 0 to 1.")
    ] = None,
    route_patterns: Annotated[
        list[str] | None, Field(description="create, update: route patterns, e.g. ['corp-*'] ([] clears).")
    ] = None,
    tool_slugs: Annotated[
        list[str] | None, Field(description="create, update: tools covered ([] = every tool).")
    ] = None,
    default_cost_type: Annotated[
        str | None, Field(description="create, update: subscription, api, local or free; '' clears.")
    ] = None,
    is_active: Annotated[bool | None, Field(description="update: true switches the account on again.")] = None,
    include_inactive: Annotated[bool, Field(description="list: also accounts that are switched off.")] = False,
) -> str:
    changes = {
        "slug": slug,
        "name": name,
        "kind": kind,
        "payer": payer,
        "reimburse_share": reimburse_share,
        "tax_recoverable_share": tax_recoverable_share,
        "route_patterns": route_patterns,
        "tool_slugs": tool_slugs,
        "default_cost_type": default_cost_type,
        "is_active": is_active,
    }
    async with _get_session_and_user() as (session, caller):
        return await _ai_billing_accounts(
            session,
            caller,
            op,
            owner=owner,
            account_id=account_id,
            changes=changes,
            include_inactive=include_inactive,
        )


@mcp.tool(
    user_text=UserText.CONTENT,
    annotations=TOOL_ANNOTATIONS["specivo_ai_reimbursement_claims"],
    summary=(
        "Monthly AI reimbursement claims for self-paid usage in company projects: op list, get, create (month YYYY-MM, "
        "ended), refresh, submit, withdraw, delete, export (CSV); admins approve, reject, paid. Needs an unlimited key."
    ),
    params={
        "op": "",
        "claim_id": "Every op but list and create: the claim ID.",
        "currency": "create: ISO currency code.",
        "user": "list: a login, or 'all' (admins).",
    },
    description=(
        "AI reimbursement claims: an employee claims back, once a month, the reimbursable part of the AI usage "
        "they paid for themselves in company projects (each account's reimburse_share x (seat cost + marginal "
        "spend)), and an administrator approves it. Ops: list (your claims; user=login or 'all' for others', "
        "administrators only; status filter); get (claim_id: the claim and its frozen entries); create (month "
        "YYYY-MM of a month that has ended, optional currency and note: a draft priced from that month); "
        "refresh (claim_id, optional note: a draft takes the current figures); submit (claim_id: draft -> "
        "submitted, amounts frozen from now on); withdraw (claim_id: submitted -> draft); delete (claim_id: a "
        "draft or rejected claim); approve, reject (optional reason the holder reads) and paid (claim_id; "
        "administrators, never on their own claim); export (claim_id: CSV). A submitted claim never changes: "
        "entries edited, re-priced, re-billed, excluded or deleted later are reported as CHANGED instead. "
        "Statuses: draft, submitted, approved, paid, rejected. Needs an unlimited API key of a person."
    ),
)
async def specivo_ai_reimbursement_claims(
    op: Annotated[
        Literal[
            "list", "get", "create", "refresh", "submit", "withdraw", "approve", "reject", "paid", "delete", "export"
        ],
        Field(
            description=("One of: list, get, create, refresh, submit, withdraw, approve, reject, paid, delete, export.")
        ),
    ],
    claim_id: Annotated[int | None, Field(description="Every op but list and create: the claim ID.")] = None,
    month: Annotated[str | None, Field(description="create: the month, YYYY-MM (it must have ended).")] = None,
    currency: Annotated[
        str | None, Field(description="create: ISO currency code (default: the instance reporting currency).")
    ] = None,
    note: Annotated[str | None, Field(description="create, refresh: your note ('' clears it on refresh).")] = None,
    reason: Annotated[str | None, Field(description="reject: the reason the holder reads.")] = None,
    user: Annotated[
        str | None, Field(description="list: a login, or 'all' for everyone's claims (administrators only).")
    ] = None,
    status: Annotated[str | None, Field(description="list: draft, submitted, approved, paid or rejected.")] = None,
) -> str:
    async with _get_session_and_user() as (session, caller):
        return await _ai_reimbursement_claims(
            session,
            caller,
            op,
            claim_id=claim_id,
            month=month,
            currency=currency,
            note=note,
            reason=reason,
            user=user,
            status=status,
        )


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_ai_spend_budgets"],
    summary=(
        "Monthly AI spend budgets on a billing account or a payer, alerting at thresholds (default [80, 100]): op list,"
        " create, update, delete. amount is a decimal string, e.g. '500'. Needs an unlimited key."
    ),
    params={
        "op": "",
        "billing_account": "create: an id or slug.",
    },
    description=(
        "AI spend budgets: a monthly budget on a billing account (a company gateway or plan, or your own "
        "account) or on everything one payer pays (employer or employee), with alerts mailed to administrators "
        "and the account holder when spend reaches a threshold, once per threshold and month. Spend is the "
        "instance spend report's (marginal spend plus seat cost) for the calendar month so far, in the budget's "
        "currency. Ops: list (administrators see every budget, anyone else the budgets on their own accounts, "
        "each with this month's spend and percent); create (billing_account as an id or slug, or payer "
        "(administrators only), plus amount and currency, optional thresholds); update (budget_id plus amount, "
        "currency, thresholds or is_active); delete (budget_id). amount is a decimal string such as '500'. "
        "thresholds: whole percents from 1 to 1000, at most 5, default [80, 100]. Budgets on company accounts "
        "and payers are for administrators; your own needs AI subscription self-service on. Needs an unlimited "
        "API key."
    ),
)
async def specivo_ai_spend_budgets(
    op: Annotated[
        Literal["list", "create", "update", "delete"], Field(description="One of: list, create, update, delete.")
    ],
    budget_id: Annotated[int | None, Field(description="update, delete: the budget ID.")] = None,
    billing_account: Annotated[
        str | int | None, Field(description="create: the billing account, an id or slug (yours first).")
    ] = None,
    payer: Annotated[
        str | None, Field(description="create: employer or employee, for a budget on that payer's whole spend.")
    ] = None,
    amount: Annotated[
        str | int | None, Field(description="create, update: the monthly budget as a string, e.g. '500'.")
    ] = None,
    currency: Annotated[str | None, Field(description="create, update: ISO currency code, e.g. USD.")] = None,
    thresholds: Annotated[
        list[int] | None, Field(description="create, update: alert percents, e.g. [50, 80, 100].")
    ] = None,
    is_active: Annotated[bool | None, Field(description="create, update: false pauses the alerts.")] = None,
) -> str:
    values = {
        "amount": str(amount) if isinstance(amount, int) and not isinstance(amount, bool) else amount,
        "currency": currency,
        "thresholds": thresholds,
        "is_active": is_active,
    }
    async with _get_session_and_user() as (session, caller):
        return await _ai_spend_budgets(
            session,
            caller,
            op,
            budget_id=budget_id,
            billing_account=billing_account,
            payer=payer,
            values=values,
        )
