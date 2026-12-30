"""AI usage entries and AI spend reports."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from specivo.mcp.ai_usage_tools import _ai_usage, _ai_usage_report, _log_ai_usage
from specivo.mcp.annotations import TOOL_ANNOTATIONS
from specivo.mcp.app import _get_session_and_user, mcp
from specivo.mcp.untrusted import UserText

_NO_COUNTERS = (
    "You cannot see your own token counters: never estimate or invent the numbers. Log only figures that come "
    "from a hook, the Specivo reporter, or the tool's own usage output (for example Claude Code's /cost). "
    "Prefer the reporter (POST /api/v1/ai-usage/ingest/) for routine logging; this tool is for one-off entries."
)


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_log_ai_usage"],
    summary=(
        "Log one AI usage entry (tokens an AI tool used). Only figures from a hook, the reporter or the tool's own "
        "usage output (e.g. /cost): never estimate. idempotency_key makes retries safe. Needs log_ai_usage."
    ),
    params={
        "cost_type": "subscription, api, local, free or unknown; omit to derive.",
        "cost_amount": "Decimal string, e.g. '0.42'; needs cost_currency.",
        "usage_date": "UTC day YYYY-MM-DD (default: started_at's day, else today).",
        "idempotency_key": "Bucket name: a retry replaces it instead of adding.",
        "started_at": "ISO 8601 instant with offset.",
        "ended_at": "ISO 8601 instant with offset.",
        "parent_session_id": "Parent session id (subagent, branch, continuation).",
        "unattended": "true for a run with nobody in the loop (cron).",
        "profile": "Agent profile, e.g. 'research'.",
        "session_id": "",
        "comments": "A short note; never prompts or code.",
    },
    description=(
        "Log one AI usage entry (tokens an AI tool used), the sibling of specivo_log_time. "
        + _NO_COUNTERS
        + "\n\nWhere it goes: issue_ref (its project), else project_key, else the issue this agent session works "
        "on (self-assigned, moved to an active status or timed) when you may log there, else unassigned. "
        "Needs log_ai_usage in the project (none for unassigned usage in your own name). on_behalf_of logs in "
        "another user's name: it needs log_ai_usage_for_others in the project and the user must be an active "
        "member; unassigned usage for someone else is for administrators only. "
        "The server prices the tokens itself. cost_type (subscription, api, local, free, unknown) defaults "
        "from the user's AI subscriptions; cost_amount + cost_currency is what the usage actually cost, used as "
        "the spend for cost_type 'api'. Entries are stored with source 'mcp' and the calling key."
        "\n\nRetries: pass idempotency_key (printable ASCII without spaces, at most 128 characters; recommended "
        "sha256 of 'v1|<tool>|<session_id>|<model>|<usage_date>') to make the call safe to repeat. The key names "
        "one bucket for the user: sending it again replaces the bucket's totals instead of adding them, and the "
        "reply ends with (created), (updated, revision N) or (unchanged). started_at and ended_at are ISO 8601 "
        "instants with an offset, stored in UTC; started_at must fall on usage_date (which defaults to its UTC "
        "day), ended_at not before it and not after the end of that UTC day."
        "\n\nAgent context: parent_session_id names the session this one was started from (a subagent's "
        "parent, a branch, a continuation after context compression); unattended=true marks a run with nobody "
        "in the loop (cron, scheduled); profile names the agent profile the usage came from. Spend reports "
        "split attended from unattended usage and group by profile."
    ),
)
async def specivo_log_ai_usage(  # noqa: PLR0913
    tool: Annotated[str, Field(description="AI tool slug, e.g. 'claude-code', 'codex', 'cursor'.")],
    model: Annotated[str, Field(description="Model name as the tool reports it, e.g. 'claude-sonnet-4-5'.")],
    input_tokens: Annotated[int, Field(ge=0, description="Input tokens, from a hook, the reporter or /cost.")],
    output_tokens: Annotated[int, Field(ge=0, description="Output tokens.")],
    project_key: Annotated[str | None, Field(description="Uppercase project identifier, e.g. ACME.")] = None,
    issue_ref: Annotated[str | None, Field(description="Issue display key, e.g. ACME-12.")] = None,
    cache_write_tokens: Annotated[int, Field(ge=0, description="Cache write tokens (5-minute cache).")] = 0,
    cache_write_1h_tokens: Annotated[int, Field(ge=0, description="Cache write tokens (1-hour cache).")] = 0,
    cache_read_tokens: Annotated[int, Field(ge=0, description="Cache read tokens.")] = 0,
    reasoning_tokens: Annotated[int, Field(ge=0, description="Reasoning (thinking) tokens.")] = 0,
    request_count: Annotated[int, Field(ge=0, description="Number of model requests, if known.")] = 0,
    provider: Annotated[str | None, Field(description="e.g. 'anthropic', 'openai'. Defaults from the tool.")] = None,
    cost_type: Annotated[
        str | None, Field(description="subscription, api, local, free or unknown. Omit to derive it.")
    ] = None,
    cost_amount: Annotated[
        str | None, Field(description="What the usage cost, as a decimal string, e.g. '0.42'. Needs cost_currency.")
    ] = None,
    cost_currency: Annotated[str | None, Field(description="ISO currency code of cost_amount, e.g. 'USD'.")] = None,
    usage_date: Annotated[
        str | None, Field(description="UTC day YYYY-MM-DD. Defaults to the UTC day of started_at, else today (UTC).")
    ] = None,
    on_behalf_of: Annotated[str | None, Field(description="Login of the user whose usage this is.")] = None,
    comments: Annotated[str | None, Field(description="A short note. Never paste prompts or code.")] = None,
    session_id: Annotated[str | None, Field(description="The tool's own session id, if known.")] = None,
    idempotency_key: Annotated[
        str | None,
        Field(description="Names the bucket, so a retry replaces it instead of counting twice. See Retries."),
    ] = None,
    started_at: Annotated[
        str | None, Field(description="When the usage started, e.g. '2026-11-23T09:15:00+07:00'.")
    ] = None,
    ended_at: Annotated[str | None, Field(description="When the usage ended, an instant with an offset.")] = None,
    parent_session_id: Annotated[
        str | None, Field(description="The parent session's id: for a subagent, a branch or a continuation.")
    ] = None,
    unattended: Annotated[
        bool, Field(description="True for a run with nobody in the loop (cron, scheduled). Default false.")
    ] = False,
    profile: Annotated[
        str | None, Field(description="The agent profile or home the usage came from, e.g. 'research'.")
    ] = None,
) -> str:
    tokens = {
        "input": input_tokens,
        "output": output_tokens,
        "cache_write_5m": cache_write_tokens,
        "cache_write_1h": cache_write_1h_tokens,
        "cache_read": cache_read_tokens,
        "reasoning": reasoning_tokens,
    }
    async with _get_session_and_user() as (session, user):
        return await _log_ai_usage(
            session,
            user,
            tool=tool,
            model=model,
            tokens=tokens,
            project_key=project_key,
            issue_ref=issue_ref,
            provider=provider,
            request_count=request_count,
            cost_type=cost_type,
            cost_amount=cost_amount,
            cost_currency=cost_currency,
            usage_date=usage_date,
            on_behalf_of=on_behalf_of,
            comments=comments,
            session_id=session_id,
            idempotency_key=idempotency_key,
            started_at=started_at,
            ended_at=ended_at,
            parent_session_id=parent_session_id,
            unattended=unattended,
            profile=profile,
        )


@mcp.tool(
    user_text=UserText.CONTENT,
    annotations=TOOL_ANNOTATIONS["specivo_ai_usage"],
    summary=(
        "Read and manage AI usage entries: op list (project_key or issue_ref, or your own; filters), get, update "
        "(entry_id + fields; reporter entries change only project, issue, comments, billing), exclude, include. Never "
        "estimate token counts."
    ),
    params={
        "op": "",
        "entry_id": "get, update, exclude, include: the entry ID.",
        "project_key": "list: the project; update: move there ('' = unassigned).",
        "issue_ref": "list: only this issue; update: attribute to it ('' clears).",
        "session_id": "list: only your entries from this agent session.",
        "payer": "list: employer, employee or unknown; update: employer or employee.",
        "billing_account": "list: id, slug or 'none'; update: slug ('' clears).",
        "cost_amount": "update: e.g. '0.42' ('' without currency clears).",
        "tool": "",
        "model": "",
        "provider": "",
        "usage_date": "",
        "comments": "",
        "excluded": "list: true = excluded only, false = counted only.",
        "unassigned": "list: true = unassigned only.",
    },
    description=(
        "Read and manage AI usage entries. Ops: list (a project's entries you may read with project_key, or "
        "issue_ref; without either, the entries logged in your name, unassigned ones included; filters "
        "user_login, tool, model, cost_type, date_from, date_to, excluded, unassigned, session_id, offset, limit; "
        "your own entries show the agent session they came from as session=, and session_id lists just that "
        "session's entries, to check what was attributed where); get "
        "(entry_id); update (entry_id plus the fields to change: project_key moves the entry, '' makes it "
        "unassigned; issue_ref, '' clears it; comments; and for entries not from the reporter the usage: tool, "
        "model, provider, usage_date, the token counts, request_count, cost_type, cost_amount + cost_currency; "
        "and on any entry the billing override: billing_account (slug of the entry user's own or an instance "
        "account; its payer becomes the entry's) or payer alone (employer or employee, no account), kept when the "
        "reporter sends the entry again; billing_account='' clears it); "
        "exclude / include (entry_id: leave an entry out of reports, or count it again). "
        "You may change entries logged in your name, or any with manage_ai_usage in their project. Entries "
        "from the reporter or an import keep their usage (only project, issue, comments and billing change) and are "
        "excluded rather than deleted. " + _NO_COUNTERS
    ),
)
async def specivo_ai_usage(  # noqa: PLR0913
    op: Annotated[
        Literal["list", "get", "update", "exclude", "include"],
        Field(description="One of: list, get, update, exclude, include."),
    ],
    entry_id: Annotated[int | None, Field(description="Entry ID, for get, update, exclude and include.")] = None,
    project_key: Annotated[
        str | None, Field(description="list: the project. update: move the entry there ('' = unassigned).")
    ] = None,
    issue_ref: Annotated[
        str | None, Field(description="list: only this issue. update: attribute to this issue ('' clears it).")
    ] = None,
    user_login: Annotated[str | None, Field(description="list with a project: only this user's entries.")] = None,
    tool: Annotated[str | None, Field(description="list: filter. update: new tool slug.")] = None,
    model: Annotated[str | None, Field(description="list: filter (aliases match). update: new model.")] = None,
    provider: Annotated[str | None, Field(description="update: new provider ('' clears it).")] = None,
    cost_type: Annotated[
        str | None, Field(description="list: filter. update: subscription, api, local, free or unknown.")
    ] = None,
    date_from: Annotated[str | None, Field(description="list: first day, YYYY-MM-DD.")] = None,
    date_to: Annotated[str | None, Field(description="list: last day, YYYY-MM-DD.")] = None,
    usage_date: Annotated[str | None, Field(description="update: new UTC day, YYYY-MM-DD.")] = None,
    excluded: Annotated[
        bool | None, Field(description="list: true for excluded entries only, false for counted ones only.")
    ] = None,
    unassigned: Annotated[bool | None, Field(description="list without a project: true for unassigned only.")] = None,
    session_id: Annotated[
        str | None,
        Field(description="list: only your own entries from this agent session (the session= value on your entries)."),
    ] = None,
    payer: Annotated[
        str | None,
        Field(
            description=(
                "list: only usage paid by employer, employee or unknown. "
                "update: employer or employee, for an override without an account."
            )
        ),
    ] = None,
    billing_account: Annotated[
        str | None,
        Field(
            description=(
                "list: only this billing account (id or slug), or 'none' for usage without one. "
                "update: slug of the billing account that paid ('' clears the override)."
            )
        ),
    ] = None,
    input_tokens: Annotated[int | None, Field(ge=0, description="update: new input token count.")] = None,
    output_tokens: Annotated[int | None, Field(ge=0, description="update: new output token count.")] = None,
    cache_write_tokens: Annotated[int | None, Field(ge=0, description="update: cache writes (5-minute).")] = None,
    cache_write_1h_tokens: Annotated[int | None, Field(ge=0, description="update: cache writes (1-hour).")] = None,
    cache_read_tokens: Annotated[int | None, Field(ge=0, description="update: cache reads.")] = None,
    reasoning_tokens: Annotated[int | None, Field(ge=0, description="update: reasoning tokens.")] = None,
    request_count: Annotated[int | None, Field(ge=0, description="update: number of requests.")] = None,
    cost_amount: Annotated[
        str | None, Field(description="update: what it cost, e.g. '0.42' ('' with no currency clears it).")
    ] = None,
    cost_currency: Annotated[str | None, Field(description="update: ISO currency of cost_amount.")] = None,
    comments: Annotated[str | None, Field(description="update: new note ('' clears it).")] = None,
    offset: Annotated[int, Field(description="list: entries to skip.", ge=0)] = 0,
    limit: Annotated[int, Field(description="list: max entries (1-100).", ge=1, le=100)] = 25,
) -> str:
    sent = {
        "input": input_tokens,
        "output": output_tokens,
        "cache_write_5m": cache_write_tokens,
        "cache_write_1h": cache_write_1h_tokens,
        "cache_read": cache_read_tokens,
        "reasoning": reasoning_tokens,
    }
    tokens = {name: count for name, count in sent.items() if count is not None}
    async with _get_session_and_user() as (session, user):
        return await _ai_usage(
            session,
            user,
            op,
            entry_id=entry_id,
            project_key=project_key,
            issue_ref=issue_ref,
            user_login=user_login,
            tool=tool,
            model=model,
            provider=provider,
            cost_type=cost_type,
            date_from=date_from,
            date_to=date_to,
            usage_date=usage_date,
            excluded=excluded,
            unassigned=unassigned,
            session_id=session_id,
            payer=payer,
            billing_account=billing_account,
            tokens=tokens or None,
            request_count=request_count,
            cost_amount=cost_amount,
            cost_currency=cost_currency,
            comments=comments,
            offset=offset,
            limit=limit,
        )


@mcp.tool(
    user_text=UserText.NAMES,
    annotations=TOOL_ANNOTATIONS["specivo_ai_usage_report"],
    summary=(
        "AI spend report in one currency: tokens, spend, API-equivalent value, leverage, grouped by group_by (user, "
        "version, sprint, model, tool, payer, ...), per period. project_key, or the whole instance (admins). Filters: "
        "dates or preset, issue_ref, release, sprint, payer."
    ),
    params={
        "project_key": "Project key; omit for the whole instance (admins).",
        "group_by": "version, sprint, user, project, issue, tool, model, payer, ... ('' = total).",
        "period": "day, week or month buckets.",
        "rate_policy": "entry_date (default), latest or a date YYYY-MM-DD.",
        "attended": "'attended' or 'unattended'.",
        "profile": "Agent profile, or 'none'.",
        "billing_account": "Id or slug, or 'none'.",
        "tool": "",
        "model": "",
        "release": "A version name or id, or 'none'.",
        "sprint": "A sprint name or id, or 'none'.",
        "route": "A route (backend the usage went through), or 'none'.",
        "payer": "employer, employee or unknown.",
    },
    description=(
        "AI spend report: AI usage grouped and totalled in one reporting currency. With project_key, the "
        "project's entries you may read; without it, the whole instance (administrators only). group_by is a "
        "comma list of version (the release), sprint, user, project, issue, tool, provider, model, cost_type,"
        " branch (default 'user'; '' for one total); an entry's release and sprint are its issue's, or those "
        "of the nearest parent issue that has one. period adds day, week or month buckets. Dates are UTC days"
        " (date_from, date_to) or a preset: 7d, 30d (default), this_month, last_month. Each row: entries, "
        "tokens, spend (marginal spend plus seat cost: subscription fees spread over the entries that used "
        "them, weighted by API-equivalent value), API-equivalent value (the same tokens at pay-per-use "
        "prices, not a bill) and leverage, and, where entries have measured agent time, agent_time (active "
        "time summed over agent threads, hours) and wall (wall clock: the union of their active spans, so "
        "parallel work counts once; not additive, the total's is computed over every entry). Amounts without "
        "an exchange rate are listed apart, never dropped. "
        "Seat cost shows only to administrators and to whoever reads every entry of the project. Rows are "
        "sorted by the grouping key; sort='spend' orders by spend. issue_ref narrows the report to one issue "
        "(its project's report; include_sub_issues adds the issues below it), e.g. for the spend total of a "
        "closing note. release and sprint narrow it to one release or sprint (a name in project_key, or an "
        "id; 'none' for entries without one), e.g. release='1.0' for what a release cost."
        "\n\nWho paid: group_by payer, billing_account and route; filter with payer (employer, employee, "
        "unknown), billing_account (an id or slug, 'none' for entries without one) and route ('none' for "
        "none). scope='organization' leaves out personal usage (no project, or a project whose payer default "
        "is employee). The reply ends with the totals per payer (spend, API-equivalent value, leverage). A "
        "personal billing account you may not see shows as 'Personal account'. reimbursable (what an employee "
        "may claim: the account's reimburse share x (seat cost + marginal spend) of employee-paid usage in "
        "projects whose payer default is employer) shows to administrators, and to a person whose report is "
        "narrowed to their own usage (user_login), where seat cost shows."
    ),
)
async def specivo_ai_usage_report(  # noqa: PLR0913
    project_key: Annotated[str | None, Field(description="Uppercase project key; omit for the instance.")] = None,
    group_by: Annotated[
        str | None,
        Field(
            description=(
                "Comma list: version, sprint, user, project, issue, tool, provider, model, cost_type, branch, "
                "attended (attended or unattended runs), profile (the agent profile), payer, billing_account, "
                "route."
            )
        ),
    ] = None,
    period: Annotated[
        str | None, Field(description="day, week or month buckets; coarsened when the range would need over 120.")
    ] = None,
    date_from: Annotated[str | None, Field(description="First UTC day, YYYY-MM-DD.")] = None,
    date_to: Annotated[str | None, Field(description="Last UTC day, YYYY-MM-DD (included).")] = None,
    preset: Annotated[str | None, Field(description="7d, 30d, this_month or last_month (without dates).")] = None,
    currency: Annotated[str | None, Field(description="ISO code; default the reporting currency.")] = None,
    rate_policy: Annotated[
        str | None, Field(description="entry_date (default), latest, or a fixed date YYYY-MM-DD.")
    ] = None,
    include_seat_cost: Annotated[bool, Field(description="Allocate subscription fees (default true).")] = True,
    user_login: Annotated[str | None, Field(description="Only this user's usage.")] = None,
    tool: Annotated[str | None, Field(description="Only this tool slug.")] = None,
    model: Annotated[str | None, Field(description="Only this model.")] = None,
    cost_type: Annotated[str | None, Field(description="subscription, api, local, free or unknown.")] = None,
    sort: Annotated[str, Field(description="key (default) or spend.")] = "key",
    issue_ref: Annotated[
        str | None, Field(description="Only this issue's usage, e.g. ACME-12 (project_key may be left out).")
    ] = None,
    include_sub_issues: Annotated[
        bool, Field(description="With issue_ref: also the usage of the issues below it.")
    ] = False,
    release: Annotated[
        str | None, Field(description="Only this release: a version name (in project_key) or id, or 'none'.")
    ] = None,
    sprint: Annotated[
        str | None, Field(description="Only this sprint: a sprint name (in project_key) or id, or 'none'.")
    ] = None,
    attended: Annotated[
        str | None, Field(description="'attended' or 'unattended' (cron, scheduled runs with nobody in the loop).")
    ] = None,
    profile: Annotated[
        str | None, Field(description="Only this agent profile, e.g. 'research', or 'none' for usage without one.")
    ] = None,
    payer: Annotated[str | None, Field(description="Only usage paid by: employer, employee or unknown.")] = None,
    billing_account: Annotated[
        str | None, Field(description="Only this billing account: an id or slug, or 'none' for usage without one.")
    ] = None,
    route: Annotated[
        str | None, Field(description="Only this route (the backend the usage went through), or 'none'.")
    ] = None,
    scope: Annotated[
        str | None, Field(description="'all' (default) or 'organization' (personal usage left out).")
    ] = None,
) -> str:
    async with _get_session_and_user(replica_read=True) as (session, user):
        return await _ai_usage_report(
            session,
            user,
            project_key=project_key,
            date_from=date_from,
            date_to=date_to,
            preset=preset,
            group_by=group_by,
            period=period,
            currency=currency,
            rate_policy=rate_policy,
            include_seat_cost=include_seat_cost,
            user_login=user_login,
            tool=tool,
            model=model,
            cost_type=cost_type,
            sort=sort,
            issue_ref=issue_ref,
            include_sub_issues=include_sub_issues,
            release=release,
            sprint=sprint,
            attended=attended,
            profile=profile,
            payer=payer,
            billing_account=billing_account,
            route=route,
            scope=scope,
        )
