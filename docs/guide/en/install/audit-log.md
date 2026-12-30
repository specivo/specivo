---
description: The security audit log — what Specivo records and what it does not, how long it keeps it, how admins read it, and the personal data it holds.
---

# Security audit log

Specivo keeps a security audit log of sign-ins, access changes, administration, single sign-on and
provisioning, and everything AI agents do over MCP. Every install records it; there is nothing to
turn on. Administrators read it under **Admin → Audit log** or through the API.

## What is recorded

Each row has a time, an **event type** (a code such as `login_failure` or `scim_user_created`), the
account that acted, and where the request came from: the client address, the request id and the
browser or client name (user agent). Rows about a project or an object name those as well. The
**details** hold ids, keys, counts and short names; see [What the details hold](#what-the-details-hold).

The viewer groups event types into categories:

| Category | What it holds |
|---|---|
| Sign-in | Password sign-ins and failures, refused credentials (`auth_failure`), password resets and changes, email address changes. |
| Access | Refused permission checks (`access_denied`), resource views through the API, searches, project membership and group changes, roles created, changed or deleted (see [Roles and permissions](roles.md#audit-log)), anonymous access settings. |
| Agents | What only agents do over MCP: reading and listing issues, wiki pages, projects, members and versions, and creating or changing issues, comments, wiki pages, versions, relations, recurring patterns, time entries and AI subscriptions. |
| Issues and wiki | Attachments, wiki page deletion and restore, sprint start and completion, tags, discarded timers. Rows written by an agent are marked **MCP**. |
| Administration | Project key renames, repository integrations moved to another provider, metadata schema changes, deactivated accounts, currencies switched on or off, reporting currency changes, exchange rates added, edited, deleted or imported, exchange rate settings and the rate fetch switched on or off, AI model prices added, changed or deleted, bundled prices loaded, other people's AI subscriptions added, changed or deleted by an administrator, AI subscription self-service switched on or off, embedding models registered, activated, retired, rebuilt and dropped, and background embedding backfills started. Admin actions on users (created, locked, password reset, API keys) are under Access as `member_change`. |
| Single sign-on | Single sign-on sign-ins and failures, accounts created, linked or unlinked, role sync, provider configuration. |
| Provisioning | SCIM user and group changes, refused SCIM requests, SCIM token changes. |
| Sessions | Revoked sessions, single sign-on logouts (including back-channel), sessions the identity provider refused to renew. |
| AI usage | AI usage logged in another person's name, entries changed by someone other than their owner, entries excluded from reports or included again, entries deleted, costs recomputed after a price change, and AI usage logged or changed by an agent over MCP. |
| API requests | What an API key or bearer token does through the REST API: every write (`api_request`) and a summary of its reads (`api_key_used`). See [REST API requests](#rest-api-requests). |

Every MCP tool call is recorded with `source: mcp` in its details, including the client address,
request id and user agent of the call. The rows of a call are written shortly after it has answered
(about a tenth of a second or more), not before. Under heavy load or while the database is
unreachable, some rows can be dropped; the `api` then logs a warning with the event types and how
many were dropped, never the rows' contents.

### REST API requests

Everything an agent does over MCP is recorded call by call. Requests made through the REST API with
an API key or a bearer token (an access token sent in the `Authorization` header) are recorded too,
by one mechanism for every route under `/api/v1/`:

| Event | Written | Details |
|---|---|---|
| `api_request` | once per write: `POST`, `PUT`, `PATCH` and `DELETE`, also when the request was refused | `method`, `route` (the route template such as `/api/v1/issues/{issue_ref}/`), `status` (the HTTP status code), `auth` (`api_key` or `token`), `api_key_id` and `api_key_name` for a key, and `params`: the path parameters that name an object (issue key, project key, wiki slug, ids, and the number of a chat, meeting or decision). A write that succeeded always has a row of its own. Past 60 refused writes in a minute, the rest are summed into one `api_request` summary row (below) |
| `api_key_used` | once per key (or token) and five minutes, for its reads: `GET` and `HEAD` | `reads` (how many), `routes` (each route template read in the window with its count), `statuses` (reads per HTTP status), `refused` (reads answered with an error status), `ips` and `user_agents` (every client address and user agent seen in the window, with counts, so a key used from a second place shows up even inside the first place's window), `window_seconds` |

An `api_request` row names the account, the client address, user agent and request id like any other
row, and the agent session when the call belongs to one (it counts in the session's call total). It
names the project when the route does, except for a `404`, which can mean the caller may not see the
project; the project key then stays in `params`. In the viewer these rows carry an **API** badge and
show `METHOD route` in the Resource column.

A refused write is recorded with its status: a `403`, `404`, `409` or `422` shows a key probing. Only
refusals count toward the limit of 60 rows a minute, so a burst of junk requests never keeps a real
write out of the log. The refusals past the limit become one summary row at the end of the minute:
`summary: true`, `writes` (how many), `routes` (`METHOD route` with counts), `statuses`, `ips` and
`user_agents`. Bodies, the query string and the
`Authorization` header are never stored, and neither is the raw path, only the template and the
parameters listed above. The row is written after the response was sent, in a transaction of its
own; if that fails, the request has already succeeded and the failure goes to the application log.
Without Valkey the read and summary windows are kept per server process and every refused write gets its own row. Each window lists at most 50 addresses, 50 user agents and 50 routes; the rest are counted in `ips_omitted`, `user_agents_omitted` and `routes_omitted`.

Not recorded here: requests made with a browser session (they have the sign-in events), the
endpoints that take batches from tools and record themselves once per batch (AI usage and agent
activity ingest, Hermes events), and a request refused for its credentials (that is `auth_failure`).

## What is not recorded

- **People's edits to issues and wiki pages in the web interface.** Editing an issue, commenting or
  changing a wiki page in the browser is not an audit event. The same edit through the REST API with
  an API key or token is recorded as `api_request`, without its content. Those changes are in the
  issue's history and the wiki page's versions, with who made them and when; an edit made with a key
  or by an agent over MCP is in both places.
- **Successful permission checks.** Opening a page you are allowed to see writes nothing; a refused
  check does (`access_denied`).
- **Requests without credentials.** A signed-out browser tab, a crawler or a port scanner calling
  the API writes nothing, and neither does a browser session that simply expired.
- **Repeated refusals.** A credential that is presented and refused (a bad token, or an invalid,
  inactive or expired API key) is recorded as `auth_failure` once a minute per client address and
  reason, not once per request. API and MCP refusals are counted apart, and those from the MCP
  endpoint are marked **MCP**. When the refused key exists (it is inactive, expired, or used from an
  address its IP allowlist doesn't include), the row's details name it (`api_key_id`), and each key
  is counted on its own. A key refused during an MCP session is recorded with the address and
  request id of the refused call.
- **Anonymous reading** of public projects.

## Reading it

**Admin → Audit log** (`/admin/audit-log/`) lists events newest first. Times are shown to the
second in your timezone; hover over one to see it in UTC, for matching against server logs.
**Show** on a row opens its details: who acted, the person an agent works for, the channel (Web,
MCP, API, SCIM, Single sign-on or System), the project, the agent session, the address, the request
id and the user agent, then the raw details. A user or project that has been deleted since shows as
`#` and its id.

### Who acted

The **User** column shows who really acted, not only the account:

- **Identity provider.** A change the identity provider made over SCIM, or a single sign-on event it
  caused (a back-channel logout, a session or group claim it sent), shows the provider's name, for example
  **Keycloak (SCIM)**, instead of a dash. The account the change was about shows in the
  **Resource** column and as **Affected user** under **Show**. A failed sign-in in the browser stays
  anonymous, and a change to a provider's settings names the administrator (or **System** for the
  command line).
- **Agents.** A row an agent wrote shows the account its key belongs to with the agent client as a
  badge (`claude-code`, `codex`, `hermes`: the name the client gave when it opened the agent session;
  the client chooses it, so trust the account, not the badge), and, for a
  service account that works for a person, **works for** and that person's login. "Works for" is
  read from the account as it is now; changes to it are themselves in the log.
- **System.** A job of the instance itself (retention, maintenance) shows **System**.

**Show** on an agent's row also lists the newest steps of its agent session (up to 10), with a
link to the session's page in the row's project.

### Quick filters

Above the filters, **Everyone**, **People only**, **Agents only** and **Denied** narrow the list in
one click and keep the other filters:

| Quick filter | Rows |
|---|---|
| People only | A person's account acting without an agent: in the browser, or with their own key outside an agent session. |
| Agents only | Service accounts, and any account acting through MCP or in an agent session. |
| Denied | Refusals and failures: `access_denied`, `auth_failure`, `login_failure`, `sso_login_failure`, `sso_session_rejected`, `scim_request_refused`, `on_behalf_of_refused`, `recurring_author_refused`, `hermes_event_rejected`, `speech_webhook_rejected`, `meeting_transcript_import_refused`, `mail_in_source_rejected`. |

The address carries it as `who=people`, `who=agents` or `who=denied`. An MCP call refused a
project permission writes `access_denied` with the call's agent session and key (`api_key_id`,
and `on_behalf_of` for an agent working for a person), so it shows under **Agents only** and
**Denied** alike; repeats are counted into one row a minute per account, key, project and
permission. Refusals of the administrator-only MCP tools are not recorded yet.

![The audit log filter bar with Category, Event type, User, Project, From, To and IP address](../../assets/img/audit-log.webp)

Filter by **Category**, **Event type**, **User**, **Project**, **From**, **To** and **IP address**.
Event type, User and Project are search fields: type a few letters and pick a suggestion (a chosen
value shows as a chip with a clear button). Event type suggests only the chosen category's types,
User searches login and display name across all accounts, and Project searches key and name across
all projects, archived ones included. **From** and **To** take a date and an optional time with
seconds, in your timezone: a date alone runs from 00:00:00 (From) to the end of the day (To), and a
time is exact, with To including that whole second. Without a From date the page shows the last 7
days: the From field is filled in with that date, and a line under the filters says so. Pick an
earlier date to look further back, or clear the field for no lower bound.

The count under the list stops at 1,000: a filter that matches more shows `1000+`, and you can
still page on (each page past that counts to its own end). Counting every row of a large log took
seconds; narrow the dates or add a filter for an exact number.

The address keeps readable values (`login=alex`, `project=ACME`, `event_type=login_failure`,
`date_from=2026-11-27&time_from=14:05:09`, or `date_from=2026-11-27T14:05:09`), so a link can be
shared. A login no account has any more still works: the page shows the events that name it (an
administrator's action on that account, a failed sign-in naming it) and what the account that had
it did. So does the key of a project that was deleted or renamed: the page shows the events of the
project that had the key. A login or key that nothing in the log names is reported under its field.

### From an account's page

On **Admin → Users → (an account)**, the time of the account's last sign-in (**Last login**, for a
person) or last API call (**Last API call**, for a service account) is a link. It opens this log
filtered to the account's login (and, for a service account, to its API requests), starting an hour before that time in your timezone, so the entry is in view without
changing a filter. Hover over the time to see it with seconds, your timezone and the UTC time. An
account that never signed in shows **Never**, with no link. Calls made before API requests were
audited (see [REST API requests](#rest-api-requests)) have no rows to land on.

The **Activity** link on the same page opens the dashboard's **Recent activity** feed for that
account alone: its issue changes, comments, wiki edits, time entries and linked commits that you
may see (the **Agents** feed for a service account). Together the two answer "what did this key
do": the audit log shows each call, the activity feed shows the changes it made.

The same data is at `GET /api/v1/admin/audit-logs/`, with the filters `event_type`, `event_types`
(repeat it for several), `user_id`, `login`, `project_id`, `ip_address`, `after`, `before`,
`offset` and `limit`. Each item carries `user_login` and `project_key`. An unknown event type or
login answers `422`.

Without `after` the API reads the 7 days before `before` (or before now), like the page. It reads
the whole history instead when you ask about a person or an address (`user_id`, `login` or
`ip_address`), since an investigation needs every event, or when you pass `all_time=true`. The
response names the range it read in `after` (`null` when there is no lower bound) and `before`.

`total_count` is exact up to 1,000 rows. Past that it is a lower bound and `total_is_lower_bound`
is `true`: the count stops one row past 1,000, or one row past the end of the page you asked for
when that lies further. A loop on `offset < total_count` still reaches every page, but the
clearer test is `has_more`, which is `true` while rows follow the page.

Each item also carries `event_id` and `schema_version` (see [Export feed](#export-feed)).

Only instance administrators can read the log. An administrator's API key works for the API; a key
limited to some projects does not.

## Export feed

To copy the log into your own log or security stack (Loki, OpenSearch, Kafka, object storage, a
SIEM), point a log shipper such as Vector, Fluent Bit or the OpenTelemetry Collector at the export
feed. Specivo keeps reading its own table; the feed is the one way out, and a shipper turns it into
any target.

```
GET /api/v1/admin/audit/export/?after=<cursor>&limit=500&profile=security
Authorization: Bearer spv_...
```

**Who may read it.** Instance administrators only: an administrator's session, or an API key of an
administrator (a person or a service account) that is not limited to projects. Everyone else gets
`403`. A reader of the feed sees every row of the instance, so give the shipper its own service
account and key, and revoke the key when the shipper goes away.

**Answer.** `application/x-ndjson`, one event per line, oldest first, then one last line with the
cursor. The header `X-Specivo-Audit-Feed: 1` names the feed version.

```json
{"event_id":"019b3c1e-7a40-7c3e-9f1a-2b6d8e0c4a11","schema_version":1,"type":"access_denied","category":"access","occurred_at":"2026-12-20T09:15:02.418Z","actor":{"type":"agent","channel":"mcp","id":12,"login":"hermes-agent","service_account":true,"client":"hermes","works_for":{"id":3,"login":"alex","as_of":"now"},"provider":null,"subject":null},"project":{"id":4,"key":"ACME"},"resource":null,"permission":"edit_issues","agent_session":{"id":981},"request_id":"5f0c...","ip_address":"192.0.2.10","user_agent":"hermes/1.4","details":{"source":"mcp","permission":"edit_issues"}}
{"next_cursor":"djF8MjAyNi0xMi0yMFQwOToxNTowMi40MTgwMDArMDA6MDB8NDQyMQ","count":1,"feed_version":1,"lag_seconds":30}
```

| Field | Meaning |
|---|---|
| `event_id` | The event's stable id (a UUIDv7). Remove duplicates by it: a replay or a retried request serves the same event again. |
| `schema_version` | The version of this event type's `details` shape. It goes up when a type's details change in a way a receiver must know about; the change is listed here. All types are at 1. |
| `type`, `category` | The event type and its category (as in the viewer's filters). |
| `occurred_at` | When the event was recorded, in UTC. |
| `actor` | Who acted (see [Who acted](#who-acted)): `type` (`user`, `agent`, `identity_provider`, `anonymous`, `system`), `channel` (`web`, `mcp`, `api`, `scim`, `sso`, `system`), the account's `id` and `login`, `service_account`, the agent `client`, `works_for` (the person, as the account is now), `provider` (`slug`, `name`) and `subject` (the account an identity provider's change was about). |
| `project`, `resource`, `permission`, `agent_session` | What the row names, or `null`. |
| `request_id`, `ip_address`, `user_agent` | Where the request came from. |
| `details` | The event's details, cut by the profile. |

**Cursor.** Store `next_cursor` from the last line and send it as `after` on the next call. The
cursor is opaque. Without `after`, the feed starts at the oldest row still kept, or at `since` (a
time with a time zone, for example `since=2026-12-01T00:00:00Z`) if you give one; `after` and
`since` together answer `422`, as does a cursor the feed did not make. An answer with no events
repeats the cursor you sent (`null` when you sent none): wait and ask again. To replay, send an
older cursor, or `since`; the feed goes back as far as [retention](#retention) keeps rows.

**Late rows.** A row's time is the start of the transaction that wrote it, and audit rows are
written just after the request they record, in batches, so a row can commit after a newer one. The
feed therefore serves only rows older than 30 seconds (`lag_seconds` on the last line), and none
newer than the start of the oldest transaction still open that writes to the database: a long
one (a large import, a long report) holds the feed back until it ends. So it never skips a row
that commits late. Set
`AUDIT_EXPORT_LAG_SECONDS` (0 to 3600) to change it; a shipper that polls every 10 to 60 seconds
is fine with the default.

**Limits.** `limit` is 1 to 2,000 events per call, 500 by default. Each call reads one page in
time order from an index, so a call costs the same at the start and the end of a large log. While
a page is full (`count` equals `limit`), ask again at once; otherwise wait before the next call.

**Profiles.** `profile=security` (the default) leaves out the details keys that can hold text
people or clients wrote, or names and email addresses, at any depth (a change list's `title`
entry goes too): `query`, `q`, `search`, `title`, `old_title`, `new_title`, `subject`,
`old_subject`, `new_subject`, `comment`, `text`, `message`, `description`, `filename`, `label`,
`note`, `notes`, `body`, `content`, `snippet`, `email`, `old_email`, `new_email`, `name`,
`old_name`, `new_name`, `display_name` and `term`. Ids, types, results and reasons stay. The
envelope (account login, `ip_address`, `user_agent`, project key) is the same in both profiles.
`profile=full` sends the details as stored. Secrets, tokens and password material are never in
audit rows, whatever the profile.

**Its own trail.** A call that served events writes one `audit_export_read` row (category
Administration): who read, from which cursor or time, how many events, the next cursor and the
profile. A call that served nothing, or only `audit_export_read` rows, writes none, so a shipper
polling a quiet instance adds no rows. Every call with an API key is also in the key's
`api_key_used` summary.

A minimal poller that keeps the cursor in a file and appends the events to a file your shipper
tails (run it every 30 seconds from cron or a systemd timer; needs `curl` and `jq`):

```sh
#!/bin/sh
set -eu
cursor=$(cat /var/lib/specivo-audit/cursor 2>/dev/null || true)
curl -fsS -H "Authorization: Bearer $SPECIVO_AUDIT_KEY" \
  "https://specivo.example.com/api/v1/admin/audit/export/?limit=2000${cursor:+&after=$cursor}" \
  > /var/lib/specivo-audit/page.ndjson
grep '"event_id"' /var/lib/specivo-audit/page.ndjson >> /var/log/specivo-audit.ndjson || true
tail -n 1 /var/lib/specivo-audit/page.ndjson | jq -r '.next_cursor // empty' > /var/lib/specivo-audit/cursor.new
[ -s /var/lib/specivo-audit/cursor.new ] && mv /var/lib/specivo-audit/cursor.new /var/lib/specivo-audit/cursor
```

The cursor is saved only after the events are written, so a stop in between serves those events
again on the next run; the receiver removes them by `event_id`.

## Retention

Rows are kept for **12 months** by default, counted in whole calendar months: on 4 November 2026
the oldest kept day is 1 November 2025. A daily job (also run when a worker starts) drops older
months. Change it with an environment variable, then restart the stack:

| Variable | Meaning |
|---|---|
| `AUDIT_LOG_RETENTION_MONTHS` | Whole months of audit log to keep before the current one. Default `12`. `0` keeps everything. |

The setting is deliberately not in the admin pages: how long security evidence is kept should not
be changeable from an administrator's session or API key.

The credential broker keeps a trail of its own (`credential_audit_logs`: every credential issued
to an agent for an external system, and every revocation). It is kept for **24 months** by
default, counted the same way, and older rows are deleted by a daily job: set
`CREDENTIAL_AUDIT_RETENTION_MONTHS` (`0` keeps everything, see
[Configuration](configuration.md)). Each run that deletes rows writes one
`credential_audit_purged` row here, also when a later batch of the run fails. The purge goes by
the row's age, not by the credential's: a credential still valid after the retention period loses
the record of its issuance, so keep the retention longer than the longest credential you issue.

The log is stored in monthly partitions of the `security_audit_logs` table, so dropping a month is
quick. The table also has a default partition, which catches rows of a month that has no partition
yet; because of it PostgreSQL cannot detach a month without a short exclusive lock on the table.
New audit rows (nearly every request writes one) wait while the job waits for that lock, so the
job waits at most one second, holds the lock for that one statement only, and otherwise gives up
and tries again the next day. A long read of the whole log (an unfiltered audit query with no
dates) is what makes it wait. A month that stays busy is logged as an error by the worker. A
month left detached but not dropped (a run that stopped half-way) is dropped by the next run. The
log is part of the database, so the [backup](backup-restore.md) includes it.

Retention leaves a trail in the log itself, written with no account (the worker):

| Event | Details |
|---|---|
| `audit_partition_dropped` | one row per month dropped: `partition` (the table), `bounds` (its date range), `rows_estimate` (PostgreSQL's row estimate; counting would read the whole month), `retention_months`, `cutoff` (the first day kept) |
| `audit_rows_pruned` | old rows deleted from the default partition: `rows`, `cutoff` |
| `audit_retention_failed` | a run that could not drop a month or delete the old default rows, or that failed as a whole (`target` `run`): `failures` (each with `target`, the error's class and `sqlstate`, never its message), `failed_days` (days in a row, UTC, with a failed run; several failed runs on one day count once), `retention_months`, `cutoff` |
| `audit_retention_recovered` | the first run without failures after failed ones, also with retention turned off: `failed_days` (the streak it ends) |

A run that changes nothing writes no row. After **3** days in a row with a failed run the admin
dashboard shows a warning until a run succeeds. `sqlstate` `55P03` (lock not available) means a long read
of the log kept the job from its lock; find it in `pg_stat_activity` and end it, and the next run
catches up.

## What the details hold

Ids, keys, slugs, names and titles of objects (file names, page titles, sprint names), codes,
counts, logins of accounts, group names, and search text cut to 500 characters. Never tokens,
secrets or anything typed as a password, and never the text of issues, comments, descriptions or
wiki pages.

A failed sign-in records the login only when it names an existing account; otherwise the row says
`login_known: false`, so a password typed into the login field by mistake is not stored. A password reset request treats
the address the same way: it is stored only when it matches an account, otherwise the row says
`email_known: false`.

### Email address changes

| Event | Account | Details |
|---|---|---|
| `email_change_requested` | the person | `new_email`, `address_in_use` (another account uses it: no link was sent), `resend` |
| `email_change_failed` | the person | `reason`: a wrong password, a missing fresh sign-in at the identity provider, or a confirmation link that was used, replaced, cancelled, expired, or whose address another account took meanwhile |
| `email_changed` | the person, or the administrator | `by` (`user` or `admin`), `target_user_id`, `target_login`, `old_email`, `new_email`, `revoked_sessions` and `calendar_feeds_revoked` |
| `member_change` with `action: "signed_out_everywhere"` | the administrator | `target_user_id`, `target_login`, `sessions_revoked`, `calendar_feeds_revoked`, `email_changes_cancelled`, `password_resets_cancelled` (see [Sign a person out everywhere](configuration.md#sign-a-person-out-everywhere)) |

A confirmation link that matches no request writes nothing. See [Your profile](../getting-started/your-profile.md#changing-your-email-address).

### Repository integrations {#repository-provider-changes}

| Event | Account | Details |
|---|---|---|
| `repository_provider_changed` | the person who saved the change | `old_provider`, `new_provider`, `old_repository`, `new_repository`, `secret_rotated`; the row names the project and the integration (`repository_integration` and its id) |

Changing an integration's provider gives it a new webhook URL and a new secret; the secret itself is
never logged. See [Repository integrations](../integrations/repositories.md#change-the-provider).

| Event | Account | Details |
|---|---|---|
| `issue_replay_key_created` | the person who made the key | `replaced`: whether another key stopped working |
| `issue_replay_key_removed` | the person who removed it | none |

The [replay key](../integrations/github-issue-mirror.md#issues-that-are-already-open) itself is never
logged. The row names the project and the integration.

### Currencies

| Event | Account | Details |
|---|---|---|
| `currency_toggled` | the administrator | `code`, `is_active` |
| `reporting_currency_changed` | the administrator, or the project manager | `scope` (`instance` or `project`), `project_key` for a project, `old`, `new`; a project's `null` means it follows the instance |

Saving the value that is already set writes nothing. See
[Currencies and the reporting currency](currencies.md).

### Development links

| Event | Account | Details |
|---|---|---|
| `development_link_detached` | the person who detached it | `issue`, `item_type` (`commit` or `pull_request`), `item_id`, `item` (the commit SHA, or `#N` / `!N`), `repository`; the row names the project and the issue |
| `development_link_moved` | the person who moved it | the same, plus `target_issue` and `target_project_id` |

A commit or pull request detached from an issue, or moved to another, through the API. Commit
messages and pull request titles are never logged. See
[Repository integrations](../integrations/repositories.md#correcting-links-detach-and-move).

### Exchange rates

| Event | Account | Details |
|---|---|---|
| `exchange_rate_created` | the administrator | `rate_id`, `rate_date`, `base`, `quote`, `rate`, `source` (`manual`) |
| `exchange_rate_updated` | the administrator | the same, plus `changes`: each changed field with `old` and `new` |
| `exchange_rate_deleted` | the administrator | the deleted rate: `rate_id`, `rate_date`, `base`, `quote`, `rate`, `source` |
| `exchange_rates_imported` | the administrator | `rows`, `created`, `updated`, `unchanged`, `date_from`, `date_to` |
| `exchange_rates_fetch_toggled` | the administrator | `enabled`, `url` |
| `exchange_rate_settings_changed` | the administrator | `changes`: `pivot`, `max_age_days` or `fetch_url`, each with `old` and `new` |

A CSV preview, a refused import and saving unchanged values write nothing. The daily fetch itself is
not an audit event; its last outcome is shown on the admin page. See [Exchange rates](exchange-rates.md).

### AI model prices

| Event | Account | Details |
|---|---|---|
| `ai_model_price_created` | the administrator | `price_id`, `provider`, `model`, `currency`, `effective_from`, `effective_to`, `source` (`admin`), `is_active`, `prices` (each set price per 1M tokens); `closed_price_id` when it ended the previous price of the model |
| `ai_model_price_updated` | the administrator | the same, plus `changes`: each changed field (`effective_to`, `is_active`, `aliases`, `note`) with `old` and `new` |
| `ai_model_price_deleted` | the administrator | the deleted price, as for `ai_model_price_created` |
| `ai_model_prices_seeded` | the administrator, or none when a worker loaded them at start | `as_of` (the bundled list's date), `inserted`, `closed`, `history_inserted`, `aliases_updated`, `unchanged`, `skipped` (counts) |

Saving unchanged values and loading a bundled list that changes nothing write nothing. The
installation's first load runs in the database migration and is not audited. See
[AI model prices](ai-model-prices.md).

### AI subscriptions

| Event | Account | Details |
|---|---|---|
| `ai_subscription_created` | the administrator | `subscription_id`, `target_user_id`, `target_login` (the person who holds it), `provider`, `plan_key`, `plan_name`, `tool_slugs`, `amount`, `currency`, `billing_period`, `starts_on`, `ends_on` |
| `ai_subscription_updated` | the administrator | the same, plus `changes`: each changed field with `old` and `new`; a changed note shows only as `notes: {"changed": true}` |
| `ai_subscription_deleted` | the administrator | the deleted subscription, as for `ai_subscription_created` |
| `ai_subscription_member_added` | the administrator | a seat on a company seat plan: `subscription_id`, `plan_name`, `member_id`, `target_user_id`, `target_login` (the member), `starts_on`, `ends_on` |
| `ai_subscription_member_updated` | the administrator | the same, plus `changes`: `starts_on` or `ends_on` with `old` and `new` |
| `ai_subscription_member_removed` | the administrator | the removed seat, as for `ai_subscription_member_added` |
| `ai_subscriptions_self_service_toggled` | the administrator | `enabled` |
| `ai_subscriptions_changed` | the account whose key an agent used, over MCP (`specivo_ai_subscriptions` adding, updating, ending or deleting, and the seat operations) | `tool: "ai_subscriptions"`, `source: "mcp"`, `op`, `subscription_ids`, `target_login` (whose subscriptions; none for a company plan), for a change the changed `fields`, and for a seat `member_id` |

Only an administrator's change to **somebody else's** subscription, or to a company seat plan, is
recorded as `ai_subscription_*`. A company plan's events have no `target_login` and add
`seat_count`; every change to its seats is recorded. People's changes to their own subscriptions, and an administrator's to their
own, are not, except that every change over MCP is `ai_subscriptions_changed`, like every agent
tool call. Notes are
never copied into the log. See [AI subscriptions](ai-subscriptions.md).


### AI billing accounts

| Event | Account | Details |
|---|---|---|
| `ai_billing_account_created` | the administrator | `account_id`, `slug`, `name`, `kind`, `owner` (`instance`, or the login of the person who owns it), `owner_user_id`, `payer`, `reimburse_share`, `route_patterns`, `tool_slugs`, `default_cost_type`, `is_active` |
| `ai_billing_account_updated` | the administrator | the same, plus `changes`: each changed field with `old` and `new` |
| `ai_billing_account_deactivated` | the administrator | as for `ai_billing_account_updated`, when the change switched the account off |
| `ai_usage_payer_default_changed` | whoever changed the project setting | `project_key`, `old`, `new` (`employer`, `employee` or `none`), `entries` and `changed` (the usage entries looked at and changed) |
| `ai_billing_accounts_changed` | the account whose key an agent used, over MCP (`specivo_ai_billing_accounts` creating, updating or switching off) | `tool: "ai_billing_accounts"`, `source: "mcp"`, `op`, `account_ids`, `owner`, and for an update the changed `fields` |

Every change to a company account is recorded, and an administrator's change to **somebody else's**
personal account. People's changes to their own accounts are not, except that every change over MCP
is `ai_billing_accounts_changed`. When a change re-prices usage, `ai_usage_costs_recomputed` is
written too. See [AI billing accounts](ai-billing-accounts.md).

### Project AI providers

| Event | Account | Details |
|---|---|---|
| `project_ai_provider_changed` | the administrator | `op` (`set` or `removed`), `project_key`; for `set` also `provider`, `model`, `host` (of the base URL) and `api_key` (`set`, `kept` or `removed`; the key itself is never recorded) |

See [Concept extraction](../projects/index.md#concept-extraction-ai).

### AI reimbursement claims

| Event | Account | Details |
|---|---|---|
| `ai_reimbursement_claim_submitted` | the person who made the claim | `claim_id`, `holder_user_id`, `holder_login`, `month` (`YYYY-MM`), `currency`, `total`, `entries`, `status_from`, `status_to` |
| `ai_reimbursement_claim_withdrawn` | the person who made the claim | the same |
| `ai_reimbursement_claim_approved` | the administrator | the same, plus `changed_entries`: entries edited, re-priced or removed since the claim was made |
| `ai_reimbursement_claim_rejected` | the administrator | the same, plus `reason_given` (the reason itself is never copied into the log) |
| `ai_reimbursement_claim_paid` | the administrator | the same |
| `ai_reimbursement_claim_exported` | whoever downloaded the CSV | the same, plus `format` |
| `ai_reimbursement_claims_changed` | the account whose key an agent used, over MCP (`specivo_ai_reimbursement_claims`) | `tool: "ai_reimbursement_claims"`, `source: "mcp"`, `op`, `claim_ids`, `holder` |

These events are in the **AI usage** category, except `ai_reimbursement_claims_changed` (**Agents**).
Making, refreshing and deleting a draft are not recorded. See
[AI billing accounts](ai-billing-accounts.md#reimbursement-claims).

### AI spend budgets

| Event | Account | Details |
|---|---|---|
| `ai_spend_budget_created` | the person who set the budget | `budget_id`, `target` (`billing_account` or `payer`), `account_id`, `account_slug`, `owner` (`instance` or the owner's login), `payer`, `amount`, `currency`, `thresholds`, `is_active` |
| `ai_spend_budget_updated` | the person who changed it | the same, plus `changes`: each changed field with `old` and `new` |
| `ai_spend_budget_deleted` | the person who removed it | the same as `ai_spend_budget_created` |
| `ai_spend_budget_alert_sent` | none (the hourly check) | the same, plus `month` (`YYYY-MM`), the `thresholds` reached, `spend` and `recipients` (how many people were emailed) |
| `ai_spend_budgets_changed` | the account whose key an agent used, over MCP (`specivo_ai_spend_budgets`) | `tool: "ai_spend_budgets"`, `source: "mcp"`, `op`, `budget_ids`, `target` |

Budgets on company accounts and payers are always recorded, and an administrator's change to
**somebody else's** budget; people's changes to their own are not, except over MCP. The first three
events are in the **Administration** category, `ai_spend_budget_alert_sent` in **AI usage** and
`ai_spend_budgets_changed` in **Agents**. See
[AI billing accounts](ai-billing-accounts.md#budgets-and-alerts).

### AI usage

| Event | Who acted | Details |
|---|---|---|
| `ai_usage_logged_for_other` | the account that logged the usage | `entry_id`, `target_user_id`, `target_login` (whose usage it is), `source`, `tool`, `provider`, `model`, `usage_date`, `project_key`, `issue`, `reporter_api_key_id`; when a reporter sends new totals for an entry it already logged for that person, `status: "updated"` and `revision` too (a re-send with nothing new writes nothing) |
| `ai_usage_updated_by_other` | the person who changed somebody else's entry | the same, plus `changes`: each changed field with `old` and `new`; a changed comment shows only as `comments: {"changed": true}` |
| `ai_usage_billing_overridden` | whoever set or cleared the billing account of an entry by hand (their own entry or somebody else's) | the entry, as above, plus `override` (`set` or `cleared`), `changes` (each of `billing_method`, `billing_account_id`, `payer` and `cost_type` that changed, with `old` and `new`) and `billing_account` (the `old` and `new` account slugs). A change made together with other fields still writes `ai_usage_updated_by_other` for those fields |
| `ai_usage_excluded`, `ai_usage_included` | whoever excluded the entry from reports, or included it again | the entry, as above |
| `ai_usage_deleted` | whoever deleted the entry | the entry, plus its `tokens` and `cost_type` |
| `ai_usage_logged`, `ai_usage_changed` | the agent account, over MCP (`specivo_log_ai_usage`; `specivo_ai_usage` updating, excluding or including an entry) | `tool: "log_ai_usage"` or `"ai_usage"`, `source: "mcp"`, and the `entry_id`; a logged entry adds `target_login`, `tool`, `model`, `usage_date`, `project_key` and `issue`, a change its `op` and the changed `fields` |
| `ai_usage_costs_recomputed` | the administrator who started the recompute | `provider`, `models`, `from`, `to`, `entries` (read), `changed`, and `before` / `after` totals per currency of the marginal cost and the API-equivalent value |
| `agent_activity_purged` | none (the daily work activity clean-up, see `AGENT_ACTIVITY_RETENTION_DAYS` in [Configuration](configuration.md)) | `cutoff` (the first day kept), `retention_days`, `deleted`, `stopped_early` (the next run deletes the rest) |

Usage people log for themselves through the web or the REST API is not recorded here: they can
always see their own entries. Over MCP, like every agent tool call, it is (`ai_usage_logged`). Comments
are free text and never copied into the log, and no prompt, code or file name is ever stored with
AI usage.

### Meeting recordings

| Event | Who acted | Details |
|---|---|---|
| `meeting_media_uploaded`, `meeting_media_deleted` | the person or agent who uploaded or deleted the recording | `number` (the meeting's), for an upload `replaced`, the type and size; an agent's row adds `on_behalf_of` |
| `meeting_media_expired` | none (the daily retention job) | `number`, `retention_days` |
| `meeting_media_rejected` | none (the probe found the upload unreadable and deleted it) | `number`, `attachment_id`, `reason`, `main_side` |
| `speech_connection_changed` | the global administrator who saved the [speech service connection](../integrations/speech-service.md) or registered its webhook again | `action` (`saved` or `webhook_registered`), `changed` (the fields that changed, `api_key` when the key did), `enabled`, `receiver_mode`, `service_host`, `api_key_changed`, `webhook_registered`, `check_ok` and `check_error_code` when the capabilities check failed; never the key or the secret |
| `speech_webhook_rejected` | none (the sender is not signed in) | `reason`: `not_configured`, `secret_unreadable`, `missing_headers`, `invalid_signature`, `stale` (timestamp more than five minutes off) or `invalid_payload`; at most one row a minute per client address and reason, the rest counted |
| `meeting_media_reprobe_requested` | the administrator who asked to probe recordings again (none from the command line) | `scope` (`all` or `meeting`), `count` (recordings reset to pending), `queued` (probes queued at once; the hourly job queues the rest), for one meeting `meeting_id` and `number`; from the command line `cli`, through an API key its principal |
| `meeting_media_download_only_inherited` | the person or agent who uploaded the recording | `number`, `attachment_id`, and `matched_meeting_id` and `matched_attachment_id`: a recording anywhere on the instance with the same bytes whose probe crashed ffprobe or that is kept download only, so the upload is kept download only from the start (the match may be in another project; the uploader is not told) |
| `meeting_media_download_only_lifted` | none (the media worker's probe of a recording kept download only succeeded, so it plays inline again: one that once crashed ffprobe and was probed again, or an upload with the bytes of one that did) | `number`, `attachment_id` |
| `meeting_media_played` | whoever played the recording | `number`, `attachment_id`, `api_key_id` (none for a browser session); an agent's row adds `on_behalf_of`, an autonomous agent's `autonomous` |
| `meeting_media_downloaded` | whoever downloaded the recording | the same; `partial` for ranges that do not include the first byte; `suppressed` when repeats were counted into this row |

Rows name the project and the meeting, never the file name. They are written before the file is
sent, not when the transfer ends, so a long download or a paused player does not delay its row.

A player fetches a recording in many small range requests, so `meeting_media_played` is written
**once per account, API key, recording, client address and hour** (UTC): the first request of the
hour writes the row and the others write nothing; they are not counted. Playing from a second
address in the same hour writes a second row (the addresses of one IPv6 /64 count as one). A
person's browser session and their API key count apart. Any `GET` of the stream counts, also one
answered `416`.

`meeting_media_downloaded` is written **once per download**: for the request that is answered
with the file's first byte (no `Range` header, or ranges that include byte 0, however they are
written). Downloads of the same recording by the same account, API key and address within a
minute are counted into the next row (`suppressed`) instead of written one by one. Every other
range request of the download route (the rest of a split or resumed download, or almost all of
the file without its first byte) writes a row with `partial`, once per account, API key,
recording, address and hour, its repeats counted. A request refused with `400` or `416` sends
nothing and writes no download row. `HEAD` requests write neither event.

The stream also sends the whole file to anyone who asks for it; such a request is recorded as
`meeting_media_played`, not as a download. The two events say which route was used, not how much
of the file a client kept.

A request refused because the caller may not open the meeting, or the meeting has no recording,
writes neither event. An agent refused only because the person it works for may not open the
meeting writes `on_behalf_of_refused` (permission `view_meetings`) instead.

A meeting write refused only because the person an agent works for cannot view the meeting
also records a throttled `on_behalf_of_refused` event. This covers the case where the person
lacks `view_meetings` in the project. The row carries the project, the requested permission,
and the actor, API key and person IDs. The meeting and its contents stay private.

While the cache server (Valkey) is unreachable, Specivo cannot tell repeated requests apart across
its workers. Each worker then keeps the hour of `meeting_media_played` itself: at most one row per
worker, account, API key, recording, address and hour, and never none. Download rows follow the
same rule: each worker keeps its own window (a minute for whole downloads, an hour for partial
ones) and counts the downloads it left out into its next row of the same key as `suppressed`. A
count is lost if its worker stops first; that is logged as a warning.

### Clients

| Event | Who | Details |
|---|---|---|
| `client_created` | the person or agent who added a [client](../integrations/chat-sources.md#clients) | `project_ids`, `home_project_id` |
| `client_updated` | whoever changed one, brought it back from the archive, moved its home or linked it to projects | `changed` (the names of the fields); `home_project_id` when the home moved; for links also `linked`, `unlinked` and `dedicated` (project ids) |
| `client_archived` | whoever archived one | `changed` |

The rows name the client by its id only, never by name, and never hold its notes.

### Conversations

| Event | Who | Details |
|---|---|---|
| `conversation_connected` | the person or agent who created the chat, or the bot that connected it | `kind`, `number`, `access`, `status`, `members` (how many); for a bot also `source_id`, `connect_code_id` and `connected_by` (the person who made the code) |
| `conversation_updated` | whoever changed its title, access, status or client | the same without `members`, and `changed` (the names of the fields); for a new retention also `old_days` and `new_days` |
| `conversation_members_changed` | whoever changed the member list; for a linked account the bot that sent the message or the code, the administrator who set the link, or whoever removed it | `added`, `removed` and `role_changed` (user ids), `origin` (`person`, or `verified_identity` for a [linked chat account](../integrations/chat-sources.md#link-your-own-chat-account)) |
| `conversation_speaker_mapped` | the person or agent who said who a sender is | `number`, `speaker_id`, `target` (`user`, `external` or `none`), `target_id`, `mapped_by` |
| `chat_account_linked` | the bot that passed on the code, or the administrator who set the link | `source_id`, `identity_id`, `user_id` (whose account it is), `by` (`code` or `administrator`) |
| `chat_link_code_checked` | the bot that asked whose a link code is, before linking the account | `user_id` (who made the code) |
| `chat_account_unlinked` | the user who removed the link, or an administrator | the same; `by` is `user` or `administrator` |
| `conversation_deleted` | whoever deleted the chat | `kind`, `number`, `access`, `status` |
| `chat_account_do_not_record_changed` | the bot that passed on what a person asked for, or an administrator | `identity_id`, `source_id`, `do_not_record`, `by` (`user` or `administrator`) |
| `conversation_erasure_previewed` | the administrator who asked what an [erasure](configuration.md#erasure-requests) would change | the same as for the next one |
| `conversation_erasure_requested` | the administrator who confirmed an [erasure](configuration.md#erasure-requests) | `accounts` (how many), `external_participant_ids`, `block`, `status`, `counts` |
| `conversation_erasure_completed` | nobody: the job that erased the person, or gave up | the same, with the final `counts`, `status` (`done` or `failed`), `error`, `confirmed_by_id` and `autonomous` |
| `conversation_legal_hold_set`, `conversation_legal_hold_cleared` | the person or agent who set a [legal hold](configuration.md#legal-hold) on a chat or a meeting's transcript, or cleared it | `kind`, `number`, `access`, `status` |
| `conversation_retention_applied` | nobody: the daily [retention run](configuration.md#conversation-retention) | `autonomous`, `months_dropped`, `months_held` and `months_blocked` (kind and month), `partitions_dropped`, `conversations` and `conversation_ids` (those that lost messages one by one, the first 500), `messages_deleted` (from those), `requests_deleted`, `message_keys_deleted`, `ingest_batches_deleted`, `failures` (what was not finished, and the kind of error), `stopped_early` |
| `conversation_passage_redacted` | the person who hid a message or a part of one, or the service account whose chat deleted a message that is hidden here | `number`, `passage_number`, `redaction_id`, `revision_id`, `whole`, `history_only`, `hidden_revisions` (a count), and `reason` (`source_deleted`) when the chat deleted it |
| `conversation_passage_deleted` | the person or agent who deleted a message, or the service account whose chat deleted some | `number`, `numbers` (the messages), `mode` (`purge`: the text is gone; `hide`: administrators can still read it), `origin` (`person` or `source`); for a source also `source_id`; `replaced_by` instead of `mode` when somebody had hidden or deleted messages from [an imported file](../integrations/chat-sources.md#import-older-history) and the chat has other ones in their place (their numbers, in the same order) |
| `conversation_request_dismissed` | the person or agent who said that a [client's request](../integrations/client-requests.md) needs nothing | `kind`, `number`, `request_id` |
| `conversation_request_reopened` | the person or agent who opened it again | the same |
| `conversation_request_reminded` | nobody: a scheduled task told people that requests wait too long | `autonomous`, `requests` (the new level of each request, 1 or 2, by its id), `notified` (how many people were told) |
| `conversation_request_issue_created` | the person or agent who created an issue from it | the same, and `issue_id` |
| `conversation_request_suggestions_asked` | the person or agent who had the project's AI provider asked for [suggestions](../integrations/client-requests.md#suggestions-of-an-ai) about a chat, which sends its latest messages there | `kind`, `number` (the chat); through an API key also the key, its agent session and `on_behalf_of` or `autonomous` |
| `conversation_request_suggestion_decided` | the person or agent who accepted or rejected a [suggestion](../integrations/client-requests.md#suggestions-of-an-ai) | `suggestion_id`, `suggestion` (`request` or `no_reply_needed`), `decision`, `request_id`; through an API key also the key, its agent session and `on_behalf_of` or `autonomous` |
| `conversation_source_created` | the administrator who added a [chat source](../integrations/chat-sources.md) | `kind`, `status`, `service_account_id`, `settings` |
| `conversation_source_updated` | the administrator who changed one | the same, and `changed` (the names of the fields) |
| `conversation_source_paused` | the administrator who paused one | the same as an update |
| `conversation_connect_code_created` | the person or agent who made a connect code | `connect_code_id`, `access` |
| `conversation_ingested` | the service account that sent messages | `source_id`, `kind`, `number`, `mode`, how many events of the call were `stored`, `updated`, `duplicate`, `stale`, `invalid` and `dropped`, and `totals` (the same counts since the chat was connected) |
| `conversation_history_imported` | the person or agent who [imported older history](../integrations/chat-sources.md#import-older-history) from a file, when the import ended | `kind`, `number`, `import_id`, `state` (`done`, `failed` or `cancelled`), `error`, `counts`, and the range of the messages in the file (`first_at`, `last_at`); through an API key also the key, its agent session and `on_behalf_of` or `autonomous` |
| `conversation_edit_suppressed` | the service account whose edits were not applied, because somebody hid text in the messages; or who sent messages that somebody had [imported from a file](../integrations/chat-sources.md#import-older-history) and deleted before | `source_id`, `kind`, `number`, `numbers` (the messages), and `deleted` (those of them that were deleted) |
| `conversation_ingest_refused` | the account whose call was refused | `source_id`, `code` (`wrong_account`, `source_paused`, `module_off`, `ingest_not_permitted`, `conversation_paused`, `conversation_archived`, `connect_code_invalid`, `link_code_invalid`, `account_already_linked` or `notice_required`), and the chat's `kind` and `number` when known |
| `conversation_notice_changed` | the administrator who published a text of the [recording notice](recording-chats.md), or changed the organisation or the contact in it | `language` and `version` of a new text; or `settings` (the names of the changed settings), followed by a row for each text that got a new version by it |
| `conversation_notice_posted` | the service account that reported the notice in a chat, or that it is pinned or no longer pinned | `source_id`, `kind`, `number`, `language`, `version`, `pinned`, `posted_at`, `first_notice_at` (what was written before is not recorded), and `reported`: language, version and time of each notice the chat did not have yet. A change of `pinned` alone is written at most once a minute |

`conversation_ingested` and `conversation_ingest_refused` are written at most once a minute per
source, chat, account and code, `conversation_edit_suppressed` at most once a minute for the same
messages. The next row counts the calls left out as `suppressed`; for sent messages the difference
between the `totals` of two rows is everything stored between them.

A change through an API key adds `api_key_id`, `agent_session_id`, and `on_behalf_of` or `autonomous`.
No row holds a title, a name or a message.

### Meeting passage links

| Event | Who acted | Details |
|---|---|---|
| `meeting_passage_links_dropped` | the person or agent who deleted the passage or replaced the transcript | `number` (the meeting's) and `conversation_id` (its transcript's), `trigger` (`delete`, `replace`, or `retention`: the passage expired, and nobody acted), and `links`: each removed link's `id`, its target's `kind` (`issue` or `wiki_page`), `target_id` and `project_id`; an agent's row adds `on_behalf_of`, an autonomous agent's `autonomous` |
| `meeting_passage_rule_links_added` | the person or agent whose transcript import or passage edit made the issue-key rule run | `number` (the meeting's) and `conversation_id` (its transcript's), and `links`: each link the rule made to an issue of another project, with its `id`, `issue_id` and `project_id`; an agent's row adds `on_behalf_of`, an autonomous agent's `autonomous`. Keys the rule could not link are never named |
| `meeting_proposal_decided` | the person or agent who accepted or rejected a meeting proposal | `number` (the meeting's), `proposal_id`, `kind` (`summary`, `decision`, `action_item` or `link`), `decision` (`accepted` or `rejected`), the proposal's `origin` (`agent` or `llm`); an accept adds `edited` and the id of what it made (`decision_id`, `issue_id`, `action_item_id` or `passage_link_id`); through an API key `api_key_id`, and `on_behalf_of` or `autonomous`. The proposed text is never in the row |

While a passage is linked to an issue or a wiki page, it cannot be deleted, and its transcript
cannot be replaced without `force_links`. A link whose target is out of reach, a wiki
page in the trash or an item of a project whose module is switched off, does not block either:
nobody can remove it by hand, so the delete or the replace removes it with the passages. Because
the page can be restored or the module switched back on, each such removal is recorded here, with
the links it took. Links that blocked nothing anyway (rejected suggestions, unconfirmed issue-key
links) are not listed, and a delete or replace that removes no such link writes nothing. A row
lists at most 200 links; a replace that removes more writes several rows.

The row is in the **Issues and wiki** category. It is not in the transcript's history, which
meeting readers see.

### Agent sessions and Hermes receivers

| Event | Who acted | Details |
|---|---|---|
| `agent_session_linked` | the agent account, over MCP (`specivo_agent_session` setting the client session ids or the working issue) | the session and, in the project of the issue, the issue; when the issue was cleared (`issue_ref=""`), `issue_cleared` holds the key it had. Clearing a session that has no issue writes nothing |
| `notifications_updated` | the agent account, over MCP (`specivo_notifications` marking notifications read or done: `read`, `done`, `read_all`) | `tool: "notifications"`, `source: "mcp"`, `op`, the `ids`, `issue_ref` or `project_key` it named, and `updated` (how many changed); in the project of the issue or project when one was named |
| `member_change` with `action: "agent_works_for_changed"` | the administrator | `target_user_id`, `target_login` (the agent), `works_for_id` and `previous_works_for_id` |
| `hermes_receiver_created`, `hermes_receiver_updated`, `hermes_receiver_deleted` | whoever managed the receiver | the receiver |
| `hermes_event_rejected` | none (the sender is not signed in) | the reason the event was refused |
| `agent_session_started`, `agent_session_ended` | the receiver's account | the session, from Hermes events |
| `agent_tool_called`, `agent_approval_requested`, `agent_approval_resolved`, `agent_subagent_started`, `agent_subagent_stopped` | the receiver's account | the step: the tool name, status and the keys it named, never what was sent to a tool or what it returned |

See [Hermes events](../ai-agents/hermes-events.md) and [Agent sessions](../ai-agents/capabilities.md#agent-sessions).

### Recurring patterns

| Event | Who acted | Details |
|---|---|---|
| `recurring_author_refused` | the pattern's author (the generator ran, nobody signed in) | the pattern, its project, `reason` (`author_inactive`, or `author_not_permitted` with the permission lacking, `add_issues` or `set_issues_private`, or `template_status_not_allowed`) and `skipped`, how many occurrences this run skipped. One row per generation run that skipped something; see [Recurring tasks](../projects/recurring-tasks.md#when-the-author-leaves) |
| `recurring_pattern_taken_over` | whoever took the series over (web page, REST or MCP) and is now its author | the pattern, its project, `previous_author_id` and `previous_author_person_id` (the person recorded for the previous author, if it was an agent); not written when the caller already was the author, unless the caller is an agent that now works for another person than the one recorded for it, or the last writer is an agent stopped by a reassignment. An agent author's edit of its series after it was moved to another person is written as this event too |
| `recurring_pattern_written_by_other` | whoever saved, skipped an occurrence of or deleted a pattern they do not author | the pattern, its project, `action` (`update`, `override`, `skip`, `split` or `delete`), `author_id`, `author_person_id`, `on_behalf_of` (the person the writer works for, if it is an agent); `fields` for an update, `occurrence_at` for an override, a skip and a split, `new_pattern_id` for a split |
| `access_denied` on a `recurring_pattern` | whoever tried to take the series over | the pattern, its project, the permission they lack themselves (`add_issues` or `set_issues_private`), `action` `take_over` and `author_id`; throttled. A refusal for the person an agent works for is `on_behalf_of_refused` instead |
| `on_behalf_of_refused` on a `recurring_pattern` | the agent that authored or last saved the pattern (the generator ran, nobody signed in) | the pattern, its project, the `reason` (`on_behalf_of_inactive`, `on_behalf_of_not_permitted` with the permission, or `on_behalf_of_reassigned`), `author_id`, and `via`: `author` when the agent authored the pattern, `last_writer` when it saved someone else's pattern last. Throttled per agent and pattern |
| `on_behalf_of_refused` with `reason` `on_behalf_of_reassigned` | the agent that authored or last saved the pattern (the generator ran, nobody signed in) | its project, `on_behalf_of` (the person the agent saved the pattern for) and `works_for` (the person it works for now, or none). Written by a generation run that skipped something while the agent works for somebody else, throttled like the agent's other `on_behalf_of_refused` rows; see [Recurring tasks](../projects/recurring-tasks.md#through-an-ai-agent) |

### Embedding models and maintenance runs {#embedding-models}

| Event | Account | Details |
|---|---|---|
| `embedding_model_registered` | the administrator who registered it | `model_id`, `model_name`, `fingerprint`, `dimensions`; through an API key also `api_key_id`, `agent_session` and `on_behalf_of` or `autonomous`; from the command line `cli` |
| `embedding_model_activated` | the administrator who activated it | `model_id`, `model_name`, `fingerprint`, `previous_model_id`, `suggestions_copied` (dismissed and accepted link suggestions carried over), and the principal as above |
| `embedding_model_retired` | the administrator who activated its replacement | `model_id`, `model_name`, `fingerprint`, `replaced_by`, and the principal as above. Before 0.20.0 this name meant a model's storage was dropped (now `embedding_model_dropped`) |
| `embedding_model_rebuilt` | the administrator who made a retired model building again | `model_id`, `model_name`, `fingerprint`, and the principal as above |
| `embedding_model_drop_requested` | the administrator who sent the `DELETE`, or none | `model_id`, `model_name`, `task_id`, `restarted` (a failed or lost drop started again), `reason` (`requested`, or `grace_period` for the automatic drop of a retired model, then with `autonomous`), and the principal as above |
| `embedding_model_dropped` | none (the worker task) | `model_id`, `task_id`, `requested_by` (the administrator's id), `dropped` (the tables whose partition was dropped), `autonomous` |
| `embedding_model_drop_failed` | none (the worker task) | `model_id`, `task_id`, `requested_by`, `error` (the error's name and code only), `autonomous`; written when the last try fails, and when the model is, or was made, the default |
| `embedding_backfill_started` | the administrator who started it | `model_id`, `model_name`, `task_id`, `restart`, and the principal as above |
| `maintenance_run_requested` | the person who asked for a full-text reindex or a link graph rebuild | `job` (`fts_reindex` or `link_rebuild`), `scope` (`instance` or `project:<id>`), `task_id`, `restart`, `force` (rebuilds only), and the key's principal as above |

The progress of these runs (`GET` on the job's status) also says who started the current run,
fresh or resumed: `requested_by_id`, `requested_by_login` and `run_options` (`restart`, and
`force` for a rebuild). A run the instance started itself (the backfill after an upgrade, a
command-line run) names nobody.

The rows name the model (`embedding_model` and its id). See
[Changing the model](semantic-search.md#changing-the-model) and
[Index existing content](semantic-search.md#index-existing-content).

### Credential audit trail

| Event | Account | Details |
|---|---|---|
| `credential_audit_purged` | none (the daily credential audit clean-up, see `CREDENTIAL_AUDIT_RETENTION_MONTHS` in [Configuration](configuration.md)) | `cutoff` (the first day kept), `retention_months`, `deleted`, `stopped_early` (the next run deletes the rest) |

The row names the trail (`credential_audit_log`, no id) and is in the **Administration** category.

### Search impressions

| Event | Account | Details |
|---|---|---|
| `project_search_impressions_changed` | the person who changed the project's `search_impressions` setting | `project_key`, `old` and `new` (`true`, `false`, or `null`: follow the project's visibility), `effective` (whether the project's results are now stored) |
| `search_impressions_purged` | none (the daily search impression clean-up, see `SEARCH_IMPRESSION_RETENTION_DAYS` in [Configuration](configuration.md)) | `cutoff` (the oldest instant kept), `retention_days`, `deleted`, `stopped_early` (the next run deletes the rest) |

A project setting change is in the **Access** category, the purge in **Administration**. Only a
person signed in may make a project start storing impressions: through an API key that is 403
`api_key_not_allowed`.

### Incoming mail

See [Incoming mail](incoming-mail/index.md).

| Event | Account | Details |
|---|---|---|
| `mail_in_settings_changed` | the administrator who saved **Admin → Incoming mail → Settings** | `changes`: for each changed setting, its `old` and `new` value |
| `mail_source_created`, `mail_source_updated`, `mail_source_secret_rotated`, `mail_source_deleted` | the administrator | `source_id`, `name`, `kind` (`http` or `imap`); an update adds `changes`, the names of the fields changed |
| `mail_source_raw_purged` | the administrator who clicked **Purge stored raw mail** | the source fields above and `files`, the number of files removed |
| `mail_in_source_rejected` | none (an HTTP source refused a request; at most one a minute per address, reason and source) | `reason`: `disabled`, `unknown_source`, `inactive_source`, `missing_secret`, `invalid_secret`, `secret_unreadable` or `secret_changed`; `source_id` when known |
| `mail_reply_accepted`, `mail_reply_rejected` | the person whose reply address was used | `inbound_message_id`, the comment's journal id when one was added, the `reason` of a refusal, the trust level and `sender_mismatch` |
| `mail_reply_addresses_revoked` | the administrator | the person whose reply addresses were revoked |
| `project_conversation_retention_changed` | the person who changed how many days the project's chats are kept | `project_key`, `old` and `new` (days, or `null`: as long as the instance); through an API key also the key, its agent session and `on_behalf_of` or `autonomous` |
| `project_conversation_suggestions_changed` | the person who switched [suggestions after new messages](../integrations/client-requests.md#suggestions-of-an-ai) on or off | `project_key`, `old` and `new`; through an API key also the key, its agent session and `on_behalf_of` or `autonomous` |
| `project_reply_by_email_changed` | the person who changed the project's **Replies by e-mail** choice | `project_key`, `old` and `new` (`true`, `false`, or `null`: follow the instance default) |
| `inbound_message_raw_read` | the administrator who downloaded a raw message or opened someone's original message | `inbound_message_id`, `source_id` |
| `inbound_message_reprocessed` | the administrator who clicked **Process again** | `inbound_message_id`, `previous_reason` |
| `inbound_mail_purged` | none (the daily clean-up) | `raw_files`, `orphan_files`, `rows`, `rows_cleared`, `tombstones_kept`, `tombstones_dropped`, `raw_retention_days`, `log_retention_days` |

Replies and revocations are in the **Sign-in** category, the project choice in **Access**, and the
rest in **Administration**. A refused delivery is also in **Denied**.

## Personal data

The audit log holds personal data, readable by every instance administrator:

- **Client addresses (IP)** and **user agents** of the people and agents it records.
- **Logins** of the accounts that acted or were acted on.
- **Email addresses** in email change events: the old and the new address, and the address a
  change was requested for.
- **Search text** people and agents entered (up to 500 characters).

Keep the retention period no longer than you need, mention the log in your privacy notice, and
include it when you answer a request for someone's data. Behind a reverse proxy, set
[`TRUSTED_PROXIES`](configuration.md#client-addresses-behind-a-proxy) so the log records the
client's address rather than the proxy's.
