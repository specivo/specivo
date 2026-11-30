---
description: Report the token usage of AI coding tools (Claude Code, Codex, Gemini CLI) to Specivo with the AI usage ingest API — batches, idempotent buckets, UTC days, issue attribution, and reporting for teammates.
---

# Reporting AI usage to Specivo

Specivo can track what your AI coding tools use: tokens, requests, the model, and the issue the
work was for. It prices that usage itself and shows it next to the time logged on issues and in
the project's spend reports. Usage gets in through one endpoint, the **AI usage ingest API**.
A reporter program reads the logs your tools write locally and sends them there.

This page is for the developer who sets up or writes such a reporter. The full contract, with
JSON Schemas and examples, is published in the Specivo repository at
[`docs/contracts/ai-usage/v1/`](https://github.com/specivo/specivo/tree/main/docs/contracts/ai-usage/v1).
Anyone can implement it.

!!! note "Agents cannot count their own tokens"
    An AI agent connected over MCP does not see its own token counters, so it cannot report
    accurate usage itself. Usage comes from the tool's local logs, read by a reporter that
    runs after a session or on a timer.

## Before you start

1. **An API key.** Create one under **Your profile → API keys** (see
   [API keys & scopes](api-keys.md)). The account that owns the key is the *reporter* of every
   record it sends.
2. **Permissions.** The account needs **Log AI usage** in the projects your usage is
   attributed to. Usage without a project needs no permission. To report for other people,
   it needs **Log AI usage for others** (see [Reporting for teammates](#reporting-for-teammates)).
3. **Check the server.** `GET /api/v1/ai-usage/ingest` returns the contract versions the
   server accepts, its limits, its clock and the AI tools it knows:

```bash
curl -s -H "Authorization: Bearer $SPECIVO_API_KEY" \
  https://your-specivo-host/api/v1/ai-usage/ingest
```

```json
{
  "versions": ["specivo.ai-usage.v1"],
  "max_records": 500,
  "max_bytes": 1048576,
  "max_age_days": 400,
  "rate_limit": {"requests": 60, "window_seconds": 60},
  "server_time": "2026-11-06T12:00:00Z",
  "tools": ["claude-code", "codex", "gemini-cli"],
  "currencies": ["EUR", "THB", "USD"]
}
```

## Send a batch

`POST /api/v1/ai-usage/ingest` takes a batch of up to 500 records:

```bash
curl -s -X POST https://your-specivo-host/api/v1/ai-usage/ingest \
  -H "Authorization: Bearer $SPECIVO_API_KEY" \
  -H "Content-Type: application/json" \
  -d @batch.json
```

```json
{
  "schema": "specivo.ai-usage.v1",
  "client": {"name": "my-usage-reporter", "version": "0.1.0"},
  "records": [
    {
      "idempotency_key": "752cc282663658a7ec3ea666eb7b7aa62c4aeda5191f2594c426edb9c558bcc4",
      "tool": "claude-code",
      "provider": "anthropic",
      "model": "claude-opus-4-6",
      "session_id": "0f6c2a1e-session",
      "usage_date": "2026-11-05",
      "started_at": "2026-11-05T09:10:00+07:00",
      "ended_at": "2026-11-05T10:40:00+07:00",
      "request_count": 42,
      "tokens": {"input": 1200, "output": 9000, "cache_write_5m": 30000, "cache_read": 900000},
      "attribution": {"issue_ref": "ACME-12", "git_branch": "feat/acme-12-login"}
    }
  ]
}
```

Only `idempotency_key`, `tool`, `model`, `usage_date` and `tokens` are required. The answer
is HTTP 200 with one result per record:

```json
{
  "schema": "specivo.ai-usage.v1",
  "server_time": "2026-11-06T12:00:01Z",
  "summary": {"received": 1, "created": 1, "updated": 0, "unchanged": 0, "rejected": 0},
  "results": [
    {
      "index": 0,
      "idempotency_key": "752cc282663658a7ec3ea666eb7b7aa62c4aeda5191f2594c426edb9c558bcc4",
      "status": "created",
      "entry_id": 1042,
      "revision": 1,
      "attribution": {"method": "explicit", "project_key": "ACME", "issue_ref": "ACME-12"},
      "warnings": [],
      "error": null
    }
  ],
  "warnings": []
}
```

Each record is stored or rejected on its own. A rejected record has `status: "rejected"` and
an `error` with a `code`, a `message` and the `field` at fault; the others are still stored.

## One record, one bucket

A record holds the **full totals** of one *bucket*: one session of one tool, with one model,
on one **UTC** day. Specivo keeps one entry per bucket, keyed by its `idempotency_key` (per
user).

- Send the whole bucket every time, not what changed since the last send. Specivo
  **replaces** the totals; it never adds them up.
- Sending the same totals again changes nothing (`unchanged`), so resending is safe. After a
  crash or a lost connection, just send the day again.
- A good key is the SHA-256 of `v1|<tool>|<session_id>|<model>|<usage_date>`.
- If someone excluded the entry from reports in Specivo, later sends update it but leave it
  excluded.

## Days and times are UTC

- `usage_date` is the day **in UTC**. A session that runs past midnight UTC becomes two
  records, one per day. In Bangkok (UTC+7), for example, the UTC day changes at 07:00 local
  time.
- `started_at` and `ended_at` need a time zone offset (`Z` or `+07:00`). `started_at` must fall
  on `usage_date` in UTC, and `ended_at` no later than the end of that day.
- `usage_date` cannot be in the future or more than 400 days ago.
- Specivo prices each record at `started_at` (or at the start of its UTC day), with the
  prices valid at that moment.

Specivo still shows days in each person's own time zone; around midnight the two can differ by
a few hours.

## Which issue the usage counts for

Specivo tries these hints in order and records which one it used:

1. **`attribution.issue_ref`**: the issue you named, for example from the `SPECIVO_ISSUE`
   environment variable (add `"issue_ref_source": "env"`). A reporter that read the issue from
   the agent's own Specivo MCP calls sends it with `"issue_ref_source": "agent_log"`; such an
   issue is tried before the steps below but is skipped, not rejected, when it cannot be used.
2. **The agent's MCP session**: if an agent connected to Specivo's MCP server was working on an
   issue between `started_at` and `ended_at`, that issue. An **unattended** run (the record sends
   `"unattended": true`, or a [Hermes event](hermes-events.md) says the session started from
   `cron`) that marked no issue but created exactly one through MCP counts as working on the issue
   it created, for the whole run (method `mcp_created`). A run that created several issues, marked
   one, or had a person in the loop is not changed by this. If usage was sent before the run marked
   an issue or created a second one, the next send moves it to the marked issue, or back to the
   project.
3. **`attribution.commits`**: the issue your commits from the session are linked to.
4. **`attribution.git_branch`**: an issue key in the branch name, such as
   `feat/acme-12-login`.
5. **`attribution.project_key`**, or **`attribution.repo`** when it matches a repository
   connected to exactly one project.
6. Otherwise the entry is **unassigned**, and can be assigned in Specivo later.

What you name (`issue_ref`, `project_key`) must work: an unknown issue, or a project where the
usage cannot be logged, rejects the record. An `agent_log` issue and what Specivo works out by
itself (steps 2 to 5) are skipped with the warning `attribution_dropped` when they cannot be
used, and the next hint is tried.

Once an entry is attributed, later sends keep its attribution, with two exceptions that only add
precision:

- An entry that has a project but no issue (for example because the agent did research before
  it picked an issue) takes an issue of **that project** found by a later send.
- An issue that Specivo inferred (from the MCP session, commits or the branch), or an earlier
  issue from the agent's log, is replaced by the issue from the agent's log.

Usage of unattended runs stored before Specivo 0.16.0 stays on the project without an issue, and
the reporter does not send it again. An operator gives it the issue its run created with
`docker compose exec api python -m specivo.cli.attribute_unattended_usage` (a dry run that only
counts; add `--apply` to write, and `--since YYYY-MM-DD` for recent entries only). It changes only
entries with a project and no issue that nobody moved, and only to an issue of the same project.
It reads the audit log, so runs older than the audit log's retention are left as they are.
Running it again changes nothing.

A send that names a different issue or project is rejected with `attribution_conflict`; move the
entry in Specivo instead. An entry a person moved in Specivo shows the method `manual`, and later
sends never change it.

## Measured agent time

A record can also say how long the agents of its bucket actually worked: `active_time_version`,
`active_seconds` (the active time of every agent thread added up) and `active_spans` (the
half-open `[start, end)` periods in which any of them was active). All three or none. The AI
usage reporter sends them for Claude Code and Codex sessions (Codex from reporter 0.6.0), and from
reporter 0.8.0 for OpenCode 2 and, more coarsely, Gemini CLI. Other tools (Hermes, OpenCode 1,
imported ccusage reports) and entries logged by hand, over REST or with `specivo_log_ai_usage`,
have none and are shown as *not measured*, never as zero.

From these Specivo shows two numbers for an issue, on its **Time** tab (see
[Time tracking](../projects/time-tracking.md#measured-agent-time-on-the-time-tab)) and its
**AI usage** tab:

| Number | What it is |
|---|---|
| **Wall clock** | The length of all spans put together: time when several agents worked at once counts once. |
| **Agent time** | `active_seconds` added up: parallel agents add up. |

Both include the sub-issues you can see unless you choose **This issue only**. A wall clock is
never the sum of other wall clocks: the wall clock of a parent with two sub-issues worked on at
the same time is less than the two added together. Excluded entries do not count; an entry moved to
another issue takes its time with it. Who sees the numbers follows the AI usage rules: everyone
counts only the entries they may read, and never entries of issues they cannot see.

`GET /api/v1/issues/{issue_ref}/agent-time/` returns them (`include_subissues`, default `true`):
`wall_seconds`, `active_seconds`, `measured_entries`, `unmeasured_entries`, `versions`,
`sessions`, `partial_view`, and the agent-logged time entries as `estimate_hours`,
`estimate_counted_hours` and `estimate_counted`. `specivo_show_issue` adds a line such as
`Agent time: 54 min wall clock, 1 h 12 min summed (measured)`. The
[AI spend reports](../projects/ai-spend-reports.md#agent-hours-and-wall-clock) show both numbers
for every row and the totals.

Because the reporter (0.6.0 or later) measures this, an agent whose sessions are reported does not need to log its
own time with `specivo_log_time`. Time an agent logs by hand is kept apart as an estimate; see
[Which number is which](../projects/time-tracking.md#which-number-is-which).

## Work activity

Next to usage, the reporter can send a summary of what the agent did on its own machine: tool runs
and their time by kind (read, search, edit, shell, tests, git, web, subagents, MCP, other), files
and lines changed, test runs and failures, subagents started and a timeline of the active spans,
one record per session, thread, UTC day and issue. Specivo shows it on the issue's
[Agents tab](capabilities.md#work-on-the-agents-machine), in the block of the session, and on the
[agent session's page](capabilities.md#a-sessions-page), split by issue, and nowhere else: not on the
Time or AI usage tabs, not in spend reports. It is not part of measured agent time.

Each record names its **privacy level**, which the reporter's configuration chooses per repository:

| Level | Adds |
|---|---|
| `counts` (the reporter's default) | Counts, durations, line totals and the labelled timeline. No names. |
| `names` | Command names without arguments, MCP server names, repository-relative file paths, the subagent type. |
| `commits` | SHAs, branches and subject lines of the commits made in the record's time. |

`names` and `commits` are opt-in, per repository. The reporter's `config.toml` sets the default
(`[activity] level`) and a level for each repository pattern; keep client repositories at `counts` or
`off`:

```toml
[activity]
level = "counts"
extra_commands = ["mytool"]      # optional: more command names the reporter may send at `names`

[activity.repos]
"github.com/acme/*" = "commits"
"github.com/client-x/*" = "counts"
"github.com/secret/*" = "off"
```

A session whose repository is unknown, and a session with git off, never gets more than `counts`; a
group that spans several repositories takes the lowest level, and a session that moves into another
repository takes that repository's level. Both levels need git. Files with secret-looking names are
counted but not named, and branches and commit subjects that look like credentials are left out. A
server that takes fewer levels receives each record at the highest level it accepts.
`ai-usage doctor` prints the level of each pattern and warns when a pattern grants more than the global
level, and `ai-usage show-payload` prints the new fields exactly as they are sent. In Specivo the
commands and files show in each thread's detail on the Agents tab, and the commits at `commits`.

Prompts, model output, file contents, diffs, command arguments, environment variables, absolute
paths and tool output are never sent at any level. Specivo rejects a record that carries anything
above its level.

The records go to `POST /api/v1/agent-activity/ingest` with the same key as the usage, after the
usage: each one names, as `usage_key`, the `idempotency_key` of a usage record of the same session
and day, and is deleted with that entry. Who may read a record follows that entry: the activity of
an entry you may not read, or of an issue you cannot see, is never shown to you. Commit SHAs stay
on the Agents tab and the session page; they are not written to the issue's `commits` metadata. The published contract,
with schemas and examples, is in the repository under `docs/contracts/agent-activity/v1/`; a server
that answers `GET /api/v1/agent-activity/ingest` with 404 takes no activity.

### Subagents and agent sessions

Work activity is also where Specivo's [agent sessions](capabilities.md#agent-sessions) get their
subagents from. Each record names its thread (the main thread or one subagent), so every subagent
thread becomes a session of its own under its parent, linked to the issues of its activity. At the
`names` or `commits` level the subagent is named by its agent type; at `counts` it is **Subagent** with a short
thread id. Without work activity a session has no subagents. While no session of the project has any
reporter data, the list says *Subagents and measured time come from the ai-usage reporter*.

From [reporter 0.10.0](https://github.com/specivo/ai-usage-reporter/releases/tag/v0.10.0), each
record can carry three optional fields, all allowed at the `counts` level:

| Field | What Specivo does with it |
|---|---|
| `active_seconds` | The thread's own active seconds. When every record of a subagent has it (and none was left out), the subagent shows its measured time instead of "about", the length of its spans. |
| `models` | The thread's requests and tokens per model (at most 20). The subagent shows its tokens and cost as a breakdown of its session's usage, never more than the session's totals. |
| `parent_thread` | The thread that started this one. A subagent started by another subagent is listed under it. An unknown parent, or a loop, hangs it under the main thread. |

The server lists the fields it takes in `optional_fields` of `GET /api/v1/agent-activity/ingest`
(Specivo 0.16.0 and later list all three, with `limits.models` 20). The reporter sends them only then,
so an older server gets the same records as before. The tokens of a `models` item may not exceed the
usage the same account reported for that session, day and model; a record that breaks this is rejected
with `invalid_record` on `models.<index>`, so push the usage before the activity. The reporter then
sends the record again without `models`.

The reporter's own pushes are not agent work: Specivo opens no agent session for the ingest calls, and
reporter 0.10.0 also marks every request with `X-Agent-Background: 1`.

## Reporting for teammates

One shared account can report for a whole team with `"on_behalf_of": "<login>"` on each
record. For that, the account needs **Log AI usage for others** in the project, and the person
must be an active member of it. Usage without a project can be reported for someone else only
by an administrator.

Every entry shows which account and key logged it, every person sees all the usage logged in
their name, and logging for someone else is written to the
[audit log](../install/audit-log.md).

So that `on_behalf_of` cannot be used to find out who has an account, an account that may not
report for others in the record's project gets the same `forbidden` answer for every login,
whether it exists or not. Send `project_key` (or `issue_ref`) with on-behalf records: only an
account with **Log AI usage for others** in that project, or an administrator, gets the precise
`target_unknown`, `target_invalid` and `target_not_member` codes.

## Costs

Send tokens; Specivo computes the cost from its [AI model prices](../install/ai-model-prices.md).

- `cost_type` says how the usage is paid: `api`, `subscription`, `local`, `free` or `unknown`.
  Leave it out and Specivo takes the default cost type of the
  [billing account](../install/ai-billing-accounts.md#how-usage-finds-its-account) the usage is
  paid through (for example `api` for a company gateway); an account without a default gives
  `unknown`. With no account, it uses `subscription` when the person has an
  [AI subscription](../install/ai-subscriptions.md) covering the tool, otherwise `unknown`. A cost
  type you send always wins.
- `route` names the backend the requests went through, as the tool names it: a gateway host, a
  provider id such as `openrouter` or a company provider profile (up to 100 characters). It decides
  who pays through the billing accounts' route patterns and never changes the price. `provider`
  stays the model's maker.
- `billing_account` names a billing account by its slug: one of the person's own or a company
  account. A slug that names nothing the person may use is ignored, and Specivo looks for the
  account as usual. The result of each record says which `payer` and `billing_account` it got.
  When you report for yourself, or as an administrator, an ignored slug adds the warning
  `billing_account_unknown`; when you report for someone else, their personal account is not named.
- When the tool knows what the provider charged, send it as `reported_cost`
  (`{"amount": "1.2345", "currency": "USD"}`). For `api` usage it is the spend.
- `input` tokens must not include cache reads or writes; send those in `cache_read`,
  `cache_write_5m` and `cache_write_1h`.
- For models with long-context prices, send two **separate** token buckets. `tokens` holds the
  requests below the model's long-context threshold, `long_context_tokens` the requests that
  crossed it. A request goes wholly into one bucket (all its input, cache and output tokens),
  and `long_context_tokens` is not a part of `tokens`: the usage is the sum of both. Specivo
  prices `tokens` at the normal prices and `long_context_tokens` at the long-context prices, so
  a request counted in both would be charged twice. See the
  [contract](https://github.com/specivo/specivo/blob/main/docs/contracts/ai-usage/v1/README.md#long-context-tokens)
  for an example.
- Token totals in Specivo (entry lists, reports, CSV exports) include both buckets. An entry with
  long-context usage shows how many of its tokens were billed at long-context prices.

## Read, correct and exclude entries

Reported usage is stored as AI usage entries, next to the ones people and agents log by hand.
The REST API mirrors time entries; every URL needs its trailing slash:

| Request | What it does |
|---|---|
| `GET /api/v1/my/ai-usage/` | The entries logged in your name, unassigned ones included. Filters: `project_key`, `unassigned`, `tool`, `model`, `cost_type`, `source`, `excluded`, `from_date`, `to_date`, `offset`, `limit`. |
| `GET /api/v1/projects/{key}/ai-usage/` | A project's entries you may read: your own and those you reported, or everyone's with **View AI usage** set to *all*. The same filters, plus `user_id` and `issue_id`. |
| `POST /api/v1/projects/{key}/ai-usage/` | Log an entry by hand: `tool`, `model`, `usage_date`, `tokens`, and optionally `issue_id`, `cost_type`, `cost` (`{"amount": "0.42", "currency": "USD"}`), `on_behalf_of` and `comments`. `POST /api/v1/my/ai-usage/` logs one without a project. |
| `GET`, `PATCH`, `DELETE /api/v1/ai-usage/{id}/` | Read, change or delete one entry. `PATCH` with `project_key` (or `null`) moves it; `tokens` changes only the classes sent; `billing_account_id` or `payer` sets the billing by hand (see below). |
| `POST /api/v1/ai-usage/{id}/exclude/`, `/include/` | Leave an entry out of reports, or count it again. |

Entries logged this way have the source `api` (with an API key) or `manual` (signed in). Agents use
the MCP tools `specivo_log_ai_usage` (source `mcp`) and `specivo_ai_usage`
(`op="list"`, `"get"`, `"update"`, `"exclude"`, `"include"`); see
[What agents can do](capabilities.md).

- You can change entries logged in your name; **Manage AI usage** in a project lets you change
  anyone's there. Moving an entry to another project is checked like logging it there.
- An entry sent by a reporter keeps its tokens, model and tool: only its project, issue,
  comments and billing account can change (anything else is `ai_usage_field_locked`). Exclude a wrong one rather than
  deleting it; a later re-send of the same bucket keeps it excluded. Only administrators delete
  reported entries.
- Changing the usage of a hand-logged entry prices it again. An edit, exclusion or deletion by
  someone other than the entry's owner is written to the [audit log](../install/audit-log.md).
- Every entry shows `payer`, `billing_method` (what decided the billing; `manual` when a person set
  it) and `billing_account` (`id`, `slug`, `name`, `kind`, `instance`; `null` without an account or
  when it is somebody else's personal account). To correct it, `PATCH` with `billing_account_id`
  (one of the entry's person's own accounts or a company account, active, and one you can see; its
  payer becomes the entry's) or with `payer` alone (`employer` or `employee`, no account). Over MCP,
  `specivo_ai_usage` `op="update"` takes `billing_account` (the slug) or `payer`. The choice is kept
  when the reporter sends the bucket again and when accounts change. `billing_account_id: null` (or
  `billing_account=""` over MCP) clears it, and Specivo resolves the billing again. An account the
  entry's person may not use is `ai_usage_billing_account_unknown`. Every change is audited as
  `ai_usage_billing_overridden`.

## Limits and errors

| Answer | Meaning |
|---|---|
| 200 | The batch was read. Check each result's `status`. |
| 400 | The body is not JSON (`invalid_json`), the envelope is wrong (`invalid_batch`), or the server does not accept the `schema` version (`unsupported_schema`). |
| 401 | No API key, or a bad one. |
| 413 | Over 500 records or over 1 MiB (`batch_too_large`): split the batch. |
| 429 | Too many batches; wait for the `Retry-After` seconds. The limit is 60 batches per minute per account by default. |

Administrators change the rate limit with the environment variable
`AI_USAGE_INGEST_RATE_LIMIT_PER_MINUTE` (see [Configuration](../install/configuration.md)).

The contract's README lists every error and warning code, and the rules for new versions: new
optional fields can appear in v1 at any time, so ignore fields you do not know in answers.
