# Scale benchmark

A repeatable check that the database holds at the size of a large instance: it loads a
synthetic dataset, times the hot service calls as different readers, runs simulated users
over HTTP against the real app, and compares two runs. Run it before a release that touches
queries on large tables, and compare with the previous release's result.

It is a developer tool and it does not run in CI: `pytest` collects only `tests/`, and only
the small unit test of the pure parts (`tests/unit/test_bench_harness.py`: the scale math, the
compare logic, the targets file, the database guard) runs with the suite. It never touches the
dev or test databases:

- it has its own compose stack, and the Makefile pins the compose project (`-p spv-bench`,
  with `COMPOSE_PROJECT_NAME`, `COMPOSE_FILE` and `COMPOSE_PROFILES` unset), so the
  `COMPOSE_PROJECT_NAME` of `.env` cannot point `bench-down -v` at the app's own stack;
- it refuses a database that is not local or not named `specivo_bench[_suffix]`
  (`BENCH_ALLOW_REMOTE=1` lifts that for a dedicated benchmark server), and the
  `DATABASE_URL` the shell already has;
- every process that runs application code (the runner, the uvicorn workers, the migrations,
  the CLI commands) gets an environment built from an allowlist (`PATH`, `HOME`,
  `VIRTUAL_ENV`, `PYTHONPATH`, `LANG`, `LC_*`, `TMPDIR`, ...) plus the bench settings, and runs
  in a scratch directory with no `.env`: mail goes to a closed loopback port, Celery tasks to the
  bench Valkey (no worker runs), uploads to the scratch directory, and the signing key is new
  each run (`BENCH_SECRET_KEY` to fix it).

The data is synthetic, the stack's password is fixed and the generated people share one
password: never restore a bench dump anywhere, and never expose the stack's ports beyond
loopback.

## What is in here

| File | What it does |
|---|---|
| `docker-compose.yml` | The stack: compose project `spv-bench`, PostgreSQL 19 + pgvector on `127.0.0.1:5495` with a disk-backed volume, Valkey on `127.0.0.1:6412`. |
| `scale.py` | Row counts per scale and the disk they need. |
| `generate.py`, `generate_sql.py`, `vocabulary.py` | The dataset generator: SQL (`INSERT ... SELECT` over `generate_series`), driven from Python. |
| `scenarios.py`, `fixtures.py`, `runner.py`, `capture.py` | The timed service calls, the rows they read, the run and the statement capture. |
| `concurrency.py`, `app.py`, `patches.py` | Simulated users over HTTP against the app started with uvicorn, and the one change the bench makes to it (a fixed query vector). |
| `env.py`, `stats.py` | The database guard and the child environment; percentiles and the result file. |
| `targets.toml` | The pass target (warm p95) of each scenario. |
| `compare.py` | The diff of two result files. |
| `results/` | Result files and the app log of the concurrency runs (ignored by git). |

## Scales and disk

`full` is the baseline size the targets are set for (5M issues). The population (500 projects, 5,000 people, 200 agents,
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

Run it on an otherwise idle machine (other load shows up in the timings); `1/100` needs about
4 GB of memory and of free disk. The whole run in one command:

```bash
sh -c 'make bench-up &&
  make bench-generate BENCH_SCALE=1/100 &&
  make bench-run ARGS="--out bench/results/run.json" &&
  make bench-concurrency ARGS="--users 30 --duration 90 --into bench/results/run.json";
  make bench-down'
```

Step by step:

```bash
make bench-up                         # the stack (PROFILE=tuned for the tuned profile)
make bench-generate                   # into the running stack; BENCH_SCALE=1/100; ARGS='--seed 7 --anchor 2026-12-01'
make bench-run                        # all scenarios, all readers -> bench/results/run-<time>.json
make bench-run ARGS='--only search issues --readers admin member --cold discard --repeat 20'
make bench-concurrency ARGS='--users 50 --duration 120 --into bench/results/run-<time>.json'
make bench-compare A=bench/results/old.json B=bench/results/new.json   # exit 1 on a regression
make bench-reset                      # empty the database, keep the stack (generate again after it)
make bench-down                       # stop the stack and delete its volume
```

Profiles: `make bench-up` starts the **shipped** profile (stock `postgresql.conf`, what a default
install runs). `make bench-up PROFILE=tuned` starts the **tuned** one (`BENCH_TUNED` in the
Makefile: `shared_buffers` 1 GB, `work_mem` 32 MB, `random_page_cost` 1.1, parallel workers,
`auto_explain` from 500 ms); size it to the machine. Bring the stack down first to switch;
`bench-generate` does not start the stack, so it never restarts it with the other profile.
`pg_stat_statements` is on in both.

Ports move with `BENCH_DB_PORT`, `BENCH_VALKEY_PORT` and `BENCH_APP_PORT` (8495); the compose
project (`spv-bench`) and its database container (`spv-bench-bench-db-1`) are fixed.
`BENCH_DATABASE_URL` points the bench at another database (then `--cold restart` is refused:
it restarts the stack's container; use `--cold discard`).

## The load check of issue mirroring

`make bench-mirror` checks the webhook path on a dataset of its own, so it needs an empty bench
database (`make bench-down && make bench-up`). A load run changes its data and spends the hourly
budgets, so the next one needs an empty database again; `--plans-only` runs on what is there.


- 21 projects with a connected repository each, 100,000 mirrored issues, 50,000 copied comments
  and 100,000 rows of the delivery log. The first repository has half of everything.
- **A backlog:** 1,000 new issues of the first repository are due at once and 60 an hour may be
  mirrored. After each sweep an issue of another repository arrives; the run reports how long it
  took, the time to claim the rows, and the page of the repositories with and without the backlog.
  Sixty of the thousand become issues, the others wait on, which is cheaper: for a backlog of many
  repositories, look at the issues per second of the bursts.
  Then the whole backlog is queued in one go, which the sweeper never does.
- **Bursts:** 100 deliveries for one project, and 100 spread over 20 projects, 20 under way at a
  time: the time to the answer and the time to the issue.
- **Plans:** the deliveries of each kind, the sweeper, the retention, the settings page, search for a
  forge number, the issue pages, a rename and a new address run once each, and every statement of
  theirs on the mirror's tables is explained with `ANALYZE` and rolled back. What the database does
  itself when an issue, project or connection is deleted is not covered. The rows each statement read
  are in the result file; only a sequential scan counts as a miss.

The app runs with two processes, the Celery worker too (`BENCH_CELERY_WORKERS`). There is no
beat: the run plays the sweeper itself. It exits with 1 on a sequential scan of the mirror's
tables, when an issue of another repository takes longer than 30 seconds behind the backlog, or
when a step did not do what it is there to measure.

```bash
sh -c 'make bench-up && make bench-mirror; code=$?; make bench-down; exit $code'
make bench-mirror ARGS='--plans-only --out bench/results/mirror.json'
make bench-mirror ARGS='--links 2000 --deliveries 2000'    # a quick trial: tables this small are read whole, so it reports misses
```

## What the runner measures

Each scenario calls the real service functions (`SearchService.search`,
`IssueService.list_issues`, `SecurityAuditService.list_events`, ...), as the route does, with an
untimed preparation for what the route's dependencies load. A scenario in a project first makes
the route's reach check (`ProjectService.require_project_access`) for its reader. Readers:

| Reader | Who |
|---|---|
| `admin` | An administrator. |
| `member` | A person in 7 projects (one of them `P1`). |
| `broad` | A person in about 125 projects. |
| `agent` | A service account acting for `member`: reads are the intersection of both. |

Admin reports and writes run as `admin` only, and so do the reads that take no reader at all
(the wiki tree, page and history, the nested-set subtree): one reader is enough there.

- Every call runs on its own connection in a transaction that is **rolled back** (services'
  commits become savepoints), so writes leave the dataset as it was. The transaction gets the
  `statement_timeout` of the scenario's request class, as a request would.
- **Cold:** the first call after the database container restarted (`--cold restart`, the
  default: shared buffers empty; the Docker VM's page cache may stay warm), or after the pool
  was dropped (`--cold discard`: new backends, no cached plans). `--cold none` skips it.
- **Warm:** `--repeat` calls (default 10) after it: p50 and p95 (nearest rank). The targets
  apply to the warm p95; `compare` uses the warm median, which is steadier over a few calls.
- `issues.list.deep_cursor` has no cold timing: its untimed cursor walk warms the caches.
- Every statement is captured with SQLAlchemy cursor events: the count of queries, and the
  slowest one of the last warm call with its `EXPLAIN (ANALYZE, BUFFERS)`: rolled back, under
  the class's statement timeout (2 minutes for a class without one), after replaying the
  `set_config` calls the call made before it (`hnsw.ef_search`, iterative scans), so a vector
  plan is the one the call got. The slowest statement of a write is not explained unless
  `--explain-writes` is passed (it would run the write once more, then roll it back).
- The query embedding of semantic and hybrid search is a fixed 384-d vector: no model loads.
  `bench/patches.py` swaps `search_service._query_vector_literal` for it in the runner and in
  the uvicorn workers (`bench.app:app`); the bench stops with an error if that function is
  renamed.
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
| `tree.descendants.epic` | admin | the nested-set subtree of the 1,000-node tree | 300 ms |
| `tree.children.visible` | all | the visible children of the big epic | 300 ms |
| `tree.insert_subtask` | admin | `IssueService.create` under the rightmost leaf of the 1,000-node tree (a small nested-set shift) | none (write) |
| `tree.insert_subtask.leftmost` | admin | the same under the leftmost leaf: the worst case, the shift moves nearly the whole tree | none (write) |
| `wiki.tree` / `wiki.history` | admin | `P1`'s page tree; a page's history | 300 ms (bench) |
| `wiki.page` | admin | a page view | 300 ms |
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

Targets are in `targets.toml`: the project's pass thresholds for the baseline size (`full`), the
tuned profile, warm (page 300 ms, autocomplete 100 ms, search 1 s, dashboard and link graph
depth 1 1 s, link graph depth 2 3 s, admin report first page 2 s). The ones marked "bench" are
this harness's own, for scenarios those thresholds do not cover. Writes have no target and are
compared between runs only.

`agents.sessions.steps` builds its conditions with
`agent_work_session_reads.project_step_conditions`, the helper the API route and the web page
use too, so the three stay the same query.

## The concurrency run

`make bench-concurrency` starts the app (`uvicorn bench.app:app`: `specivo.main:app` with the
fixed query vector; `BENCH_APP_WORKERS` workers, default 2, its own pool and statement timeouts,
rate limits off) on the bench database, after checking that its port is free, signs in `--users` simulated users (the administrators, then Developers and Managers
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
exit 0). `make bench-compare` exits 1 when:

- the runs are not comparable: another scale, seed or anchor day, or other server settings
  (`ARGS=--force` compares them anyway);
- a scenario regressed: its warm median more than `--threshold` (default 25%) *and* more than
  `--min-delta-ms` (default 10 ms) slower, or it fails now;
- a scenario of the first run is missing from the second, unless the second was a declared
  subset (`--only` / `--readers`, recorded in its `options`);
- an HTTP endpoint's error rate grew by more than half a percent of its requests, or its p95
  regressed as above.

It also lists improvements and scenarios found in one file only. Compare runs of the same
machine, too: the settings check cannot see the hardware.

A slow scenario: read its `top_statement.plan` first (a sequential scan of a large table, a
sort spilling to disk, a nested loop over thousands of rows), then the `pg_stat_statements` top
20 for what the whole run spent its time on.
