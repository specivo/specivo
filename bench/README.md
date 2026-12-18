# Scale benchmark

A repeatable check that the database holds at the size of a large instance: it loads a
synthetic dataset, times the hot service calls as different readers, runs simulated users
over HTTP against the real app, and compares two runs. Run it before a release that touches
queries on large tables, and compare with the previous release's result.

It is a developer tool. It is not part of the test suite (`pytest` collects only `tests/`) or
of CI, and it never touches the dev or test databases: it has its own compose stack and refuses
a database whose name does not contain `bench`.

## What is in here

| File | What it does |
|---|---|
| `docker-compose.yml` | The stack: compose project `spv-bench`, PostgreSQL 19 + pgvector on `127.0.0.1:5495` with a disk-backed volume, Valkey on `127.0.0.1:6412`. |
| `scale.py` | Row counts per scale and the disk they need. |
| `generate.py`, `generate_sql.py`, `vocabulary.py` | The dataset generator: SQL (`INSERT ... SELECT` over `generate_series`), driven from Python. |
| `scenarios.py`, `fixtures.py`, `runner.py`, `capture.py` | The timed service calls, the rows they read, the run and the statement capture. |
| `concurrency.py` | Simulated users over HTTP against the app started with uvicorn. |
| `targets.toml` | The pass target (warm p95) of each scenario. |
| `compare.py` | The diff of two result files. |
| `results/` | Result files and the app log of the concurrency runs (ignored by git). |

## Scales and disk

`full` is the baseline of the Benchmark Plan (wiki page "Database Scalability Review 2026-12 -
Benchmark Plan", SPECIVO project). The population (500 projects, 5,000 people, 200 agents,
20 roles, groups) is the same at every scale; everything else scales.

| Scale | Issues | Journals (comments) | Wiki pages / versions | Search chunks and vectors | Links | Audit rows | AI usage | Disk (est.) |
|---|---|---|---|---|---|---|---|---|
| `1/100` | 50k | 500k (200k) | 5k / 50k | about 300k | 200k | 2M | 500k | about 4 GB |
| `1/10` | 500k | 5M (2M) | 50k / 500k | about 3M | 2M | 20M | 5M | about 30 GB |
| `full` | 5M | 50M (20M) | 500k / 5M | about 30M | 20M | 200M | 50M | about 290 GB |

`python -m bench sizes` prints the same from the code. Any fraction works too
(`BENCH_SCALE=0.002`). The generator refuses a scale whose estimate is over `--max-disk-gb`
(default 5), so pass `ARGS='--max-disk-gb 40'` for `1/10`. Check free disk first: the estimate
includes the WAL (`max_wal_size` 1 GB) and room for index builds. `full` needs a server, not a
laptop.

On Docker Desktop the volume lives in the Docker VM's disk image, whose free space is usually
much smaller than the host's (`docker run --rm alpine df -h /`); the generator checks that free
space against the estimate before it starts. `BENCH_MAX_WAL_SIZE=256MB` (passed to `make
bench-up`) keeps the WAL smaller on a tight disk.

Load time grows with the triggers the rows go through (the audit `issue_ids` rule and the
full-text vectors are the slow ones) and with the read-model rebuild of the agent sessions. On
a laptop, `1/300` loaded in about 17 minutes (12 of them the audit rows, about 1 ms a row);
expect about an hour for `1/100`, most of a day for `1/10`, and several days for `full`.

## The dataset

- **Projects:** issues per project skewed (`random()^3`): project `P1` holds about 12.6%, the
  median a few tenths of a percent. 60% are public (`P1` always). Every hundredth project uses
  the `simple` full-text configuration.
- **People:** 5,000 people (the first five are administrators), one in ten reading in Thai in
  the `Asia/Bangkok` time zone. People are in 2-8 projects; 20 "broad" members are in about
  125. 200 agents (service accounts), each working for a person and a member of that person's
  projects. 6 roles from the seed plus 14 custom ones with every issue visibility.
- **Issues:** 5% private, 30% with metadata, 25% with dates, 40% in a version. In `P1`: an epic
  with up to 20,000 children, a 1,000-node tree (four children per node), and tag, version and
  assignee hubs holding half the project. Elsewhere small trees of up to four issues.
- **Journals and comments**, **wiki pages with versions** and trees of pages, **search
  sources and chunks** (issues, comments, wiki sections) with their SHA-256 content hashes,
  **384-d vectors** (`halfvec`, the default local model's size) clustered per project as a
  centroid plus noise, **entity vectors** of issues and pages.
- **Links:** mentions from issues and comments, targets skewed hard (`random()^4`), so the
  first issues are hubs with thousands of inbound links. Suggested links for a fifth of the
  issues.
- **Agents:** MCP connection windows per agent, the agents' tool calls in the audit log
  (naming issues by key), and AI usage entries reported under those windows' sessions.
- **Audit log:** twelve monthly partitions (made by the app's partition code) of sign-ins,
  searches, reads, permission checks and admin actions, and a person whose login changed after
  the rows were written (the former-login filter).
- **AI usage:** twelve months, from 300 heavy users and the agents.
- **Text:** a fixed English vocabulary drawn with a Zipf-like law, so `server` and `error`
  appear in a large share of the rows and `quixotically` in none. Addresses come from the
  documentation ranges (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`).

Everything is deterministic: a dataset depends on `--seed` (default 42), the scale and the
anchor day (`--anchor`, default today, UTC; the data ends on it).

### How the derived data stays right

The generator loads into a database that `alembic upgrade head` and `specivo.cli.seed` just
made, and goes through the release's triggers rather than around them:

| Derived data | How |
|---|---|
| Audit `issue_ids` | The `trg_security_audit_issue_ids` trigger fills it on insert; checked: no row has `NULL`. |
| AI usage rollup | The delta triggers fire on insert; then `specivo.cli.ai_usage_rollup --compact` and its check. |
| Nested sets | Issues get `parent_id`; `specivo.cli.issue_trees --fix --all` numbers every tree, then its check must pass. |
| Search chunk hashes | Written as `sha256(convert_to(content, 'UTF8'))`; checked against the content. |
| Current wiki version, full-text vectors, chunk embedding project | Their triggers, on insert. |
| Agent sessions read model | `specivo.cli.rebuild_agent_sessions --apply`. |
| Vector indexes | Dropped before the vectors load and built again from their own definitions (`maintenance_work_mem` 1 GB). |

Then `VACUUM (ANALYZE)`. What was made (counts, timings, checks, the reader ids) is stored in
`bench_gen.meta` in the bench database.

## How to run

Heavy runs go through `test-lock` (one per project at a time, admitted by memory), with stack
up, generation, runs and stack down in one command:

```bash
test-lock run --label "specivo: scale bench" --mem 4 -- sh -c '
  make bench-generate BENCH_SCALE=1/100 &&
  make bench-run ARGS="--out bench/results/run.json" &&
  make bench-concurrency ARGS="--users 30 --duration 90 --into bench/results/run.json";
  make bench-down'
```

Step by step:

```bash
make bench-up                         # the stack (PROFILE=tuned for the tuned profile)
make bench-generate                   # BENCH_SCALE=1/100 by default; ARGS='--seed 7 --anchor 2026-12-01'
make bench-run                        # all scenarios, all readers -> bench/results/run-<time>.json
make bench-run ARGS='--only search issues --readers admin member --cold discard --repeat 10'
make bench-concurrency ARGS='--users 50 --duration 120 --into bench/results/run-<time>.json'
make bench-compare A=bench/results/old.json B=bench/results/new.json   # exit 1 on a regression
make bench-reset                      # empty the database, keep the stack (generate again after it)
make bench-down                       # stop the stack and delete its volume
```

Profiles: `make bench-up` starts the **shipped** profile (stock `postgresql.conf`, what a default
install runs). `make bench-up PROFILE=tuned` starts the **tuned** one (`BENCH_TUNED` in the
Makefile: `shared_buffers` 1 GB, `work_mem` 32 MB, `random_page_cost` 1.1, parallel workers,
`auto_explain` from 500 ms); size it to the machine. Bring the stack down first to switch.
`pg_stat_statements` is on in both.

Ports and names move with `BENCH_DB_PORT`, `BENCH_VALKEY_PORT`, `BENCH_APP_PORT` (8495) and
`BENCH_COMPOSE_PROJECT`.

## What the runner measures

Each scenario calls the real service functions (`SearchService.search`,
`IssueService.list_issues`, `SecurityAuditService.list_events`, ...), as the route does, with an
untimed preparation for what the route's dependencies load. Readers:

| Reader | Who |
|---|---|
| `admin` | An administrator. |
| `member` | A person in 7 projects (one of them `P1`). |
| `broad` | A person in about 125 projects. |
| `agent` | A service account acting for `member`: reads are the intersection of both. |

Admin reports and writes run as `admin` only.

- Every call runs on its own connection in a transaction that is **rolled back** (services'
  commits become savepoints), so writes leave the dataset as it was. The transaction gets the
  `statement_timeout` of the scenario's request class, as a request would.
- **Cold:** the first call after the database container restarted (`--cold restart`, the
  default: shared buffers empty; the Docker VM's page cache may stay warm), or after the pool
  was dropped (`--cold discard`: new backends, no cached plans). `--cold none` skips it.
- **Warm:** `--repeat` calls (default 5) after it: p50 and p95 (nearest rank). The targets apply
  to the warm p95.
- Every statement is captured with SQLAlchemy cursor events: the count of queries, and the
  slowest one of the last warm call with its `EXPLAIN (ANALYZE, BUFFERS)` (rolled back).
- The query embedding of semantic and hybrid search is a fixed 384-d vector: no model loads.
- The result file also holds the server settings, the database size, the top 20 statements of
  `pg_stat_statements` (reset at the start), and the `statement_timeout` a session gets per
  request class, as the server reports it.

| Scenario | Readers | Measures | Target (warm p95) |
|---|---|---|---|
| `search.keyword.common` / `absent` / `phrase` / `identifier` | all | keyword search: two frequent words, a word in no row, a quoted phrase, an issue key | 1 s |
| `search.keyword.wiki` / `comments` | all | keyword search limited to wiki pages, to comments | 1 s |
| `search.hybrid.global` / `small_project` / `largest_project` | all | hybrid search everywhere, in a median public project, in `P1` | 1 s |
| `search.semantic.with_count` | all | semantic search with its total count | 1 s |
| `issues.list.default` / `updated` | all | `P1`'s issue list, default sort and by `updated_at`, capped count | 300 ms |
| `issues.list.metadata` / `tag` | all | `P1`'s list filtered by a metadata key, by the hub tag | 300 ms |
| `issues.list.deep_cursor` | all | the page after walking about 10,000 rows of `P1` with keyset cursors | 300 ms |
| `issues.list.all_projects` | all | every visible project's open issues | 300 ms |
| `issues.autocomplete.match` / `no_match` | all | autocomplete on a frequent word, on a word in no row | 100 ms |
| `tree.descendants.epic` | all | the nested-set subtree of the 1,000-node tree | 300 ms |
| `tree.children.visible` | all | the visible children of the big epic | 300 ms |
| `tree.insert_subtask` | admin | `IssueService.create` under a leaf of the 1,000-node tree (nested-set shift) | none (write) |
| `wiki.tree` / `wiki.history` | all | `P1`'s page tree; a page's history | 300 ms (bench) |
| `wiki.page` | all | a page view | 300 ms |
| `wiki.edit_chunk_diff` | admin | `WikiService.update_page` changing one section of three: the chunk diff re-index | none (write) |
| `links.hub.depth1` / `depth2` | all | the link graph of the hub issue | 1 s / 3 s |
| `links.suggested` | all | an issue's suggested links (the `similar` kind) | 1 s |
| `dashboard.activity` | all | the dashboard activity feed | 1 s |
| `audit.first_page` / `all_time` / `project` / `ip` / `former_login` | admin | the audit log: default range, all time, `P1`, one address, a login no user has now | 2 s |
| `ai.report.instance` / `ai.report.project` | admin (+ members for project) | the AI spend report for 30 days, by person, from the rollup | 2 s |
| `ai.budget.month` | admin | the budget spend of the month so far | 2 s |
| `ai.report.instance.raw_entries` | admin | the instance report with the rollup off, for comparison | none |
| `agents.sessions.list` | all | `P1`'s agent session list | 1 s (bench) |
| `agents.sessions.steps` | admin | the steps of `P1`'s busiest session (reads `security_audit_logs.issue_ids`) | 1 s (bench) |
| `agents.issue_tab` | all | the Agents tab of the issue with the most agent steps | 1 s (bench) |

Targets come from the plan's "Pass thresholds" (`targets.toml`; the plan states them for the
baseline size, the tuned profile, warm). The ones marked "bench" are this harness's own, for
scenarios the plan does not list. Writes have no target and are compared between runs only.

## The concurrency run

`make bench-concurrency` starts the app (`uvicorn specivo.main:app`, `BENCH_APP_WORKERS`
workers, default 2, its own pool and statement timeouts, rate limits off) on the bench
database, signs in `--users` simulated users (the administrators, then Developers and Managers
of `P1`), and lets each loop over a request mix with a think time of `--think-min` to
`--think-max` seconds (0.5-2): issue lists and a cursor walk, autocomplete, issue detail,
keyword search, hybrid search in a project, the hub's links, a wiki page, the audit log
(administrators only), the AI report, and writes (comments, subtasks under `P1`'s epic, about
15% of the requests). It reports requests, throughput, p50/p95/p99 overall and per endpoint, and
errors by kind, with the statement-timeout 503s (`code == "statement_timeout"`) counted on their
own. The writes stay: generate again for a clean dataset.

## Reading the results

`bench/results/run-<time>.json`:

- `scenarios`: one row per scenario and reader: `cold_ms`, `warm_ms`, `p50_ms`, `p95_ms`,
  `queries`, `target_ms`, `passed` (`null` without a target), `error`, and `top_statement` with
  its SQL and plan.
- `concurrency`: the HTTP run, when added with `--into`.
- `dataset`, `database` (settings, size, `pg_stat_statements` top 20), `statement_timeouts`,
  `commit`, `options`.

`make bench-run` exits 1 when a target is missed or a scenario fails (`--no-fail` to always
exit 0). `make bench-compare` lists regressions (a warm p95 more than `--threshold`, default
25%, *and* more than `--min-delta-ms`, default 10 ms, slower; a scenario that fails now; more
HTTP errors), improvements, and scenarios in one file only; it exits 1 on a regression. Compare
runs of the same scale, profile and machine.

A slow scenario: read its `top_statement.plan` first (a sequential scan of a large table, a
sort spilling to disk, a nested loop over thousands of rows), then the `pg_stat_statements` top
20 for what the whole run spent its time on.
