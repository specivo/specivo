# Specivo

**English** | [简体中文](README.zh-CN.md)

<p align="center">
  <a href="https://specivo.io"><img src="https://specivo.io/static/img/og/cover-en-v3.jpg" alt="Specivo — Your company's work, connected." width="820"></a>
</p>

**Your company's work, connected.** Specivo is a self-hosted, open-source alternative to Jira,
Confluence and Redmine. Issues, plans, wiki pages, meetings and decisions live in one place and link
to each other: a decision made in a meeting leads to the issue that carries it out and the page that
documents it. AI agents work in it through MCP, and Specivo shows what your team's AI tools cost:
per person, per feature, down to each agent session.

Open source. No per-seat pricing. Runs on your own servers.

## AI usage and spend tracking

<p align="center">
  <a href="https://specivo.io/ai-usage/"><img src="docs/assets/readme/ai-spend-ledger.png" alt="AI spend flowing from each person into the features they worked on, with the company total (demo data)" width="640"></a>
</p>

Your team uses Claude Code, Codex, Cursor and other AI tools every day, on personal plans, company
seats and API keys. The invoice says how much. Specivo shows who spent it, and on which feature.

- **Collected automatically.** The open-source [`ai-usage`](https://github.com/specivo/ai-usage-reporter)
  reporter reads the local logs of Claude Code, Codex, Gemini CLI, OpenCode and Hermes Agent and
  sends only usage numbers: never prompts, code or file contents.
- **Every session tied to its issue.** Usage is attributed to the issue the agent worked on, from
  its own Specivo calls, commits, branch names or the repository. Long sessions are split per issue.
- **Drill down.** From the company total to a project, a person, a feature and the sessions behind
  it, with charts by person, tool, model and project.
- **All kinds of cost.** Personal plans, team seats and pay-per-use API keys in one view, in any
  currency, priced from a bundled list of 300+ models.
- **On every issue.** Open an issue to see what it cost in AI, its sub-issues included:

<p align="center">
  <img src="docs/assets/readme/ai-usage-issue-tab.png" alt="The AI usage tab of an issue: spend, API-equivalent value, tokens and people, spend by person, by tool and by model, and value per week (demo data)" width="720">
</p>

More on [specivo.io/ai-usage](https://specivo.io/ai-usage/) and in the user guide:
[Reporting AI usage](https://specivo.io/docs/specivo/ai-agents/reporting-ai-usage/) · [AI usage of a project, an issue and you](https://specivo.io/docs/specivo/projects/ai-usage/) · [AI spend reports](https://specivo.io/docs/specivo/projects/ai-spend-reports/).

## Hermes Agent

Specivo can be the issue tracker, wiki and cost ledger of
[Hermes Agent](https://github.com/NousResearch/hermes-agent). The
[Specivo plugin for Hermes](https://github.com/specivo/hermes-agent-specivo) connects the two:

- **One setup command.** `hermes specivo setup` writes the Specivo MCP server and the signed event
  webhook into Hermes's `config.yaml`, after showing the changes and backing up the file.
  `hermes specivo doctor` checks the result.
- **Every session on its issue.** Each Hermes session, its subagents included, becomes an agent
  session in Specivo, linked to the issue it works on. The issue's **Agents** tab shows its sessions
  with their tool calls, approvals and cost. Specivo keeps metadata only: tool names, status and
  durations, never tool arguments or output.
- **Issues as Kanban cards (optional).** Assign an issue to the agent's account and it becomes a
  Hermes Kanban card. A claimed card moves the issue to In Progress, a completed card posts its
  summary and resolves it, and a blocked card posts the reason.
- **Memory (optional).** Hermes recalls matching issues and wiki pages before each turn and saves
  notes worth keeping to the wiki.
- **Cost.** The `ai-usage` reporter reads Hermes's own session store, so its spend appears per
  issue, per person and per model next to your other AI tools. An agent's usage can be billed
  through the person it works for.

```bash
hermes plugins install specivo/hermes-agent-specivo --ref <commit>
hermes plugins enable specivo
hermes specivo setup --url https://your-specivo-host --receiver-url <receiver URL> --project ACME
```

Setup steps: the [plugin README](https://github.com/specivo/hermes-agent-specivo#readme) and
[Hermes Agent activity](https://specivo.io/docs/specivo/ai-agents/hermes-events/) in the user guide.
Hermes Agent is a product of Nous Research; the plugin is not affiliated with or endorsed by Nous
Research.

## The problem

Teams lose knowledge constantly. Decisions get made in chat and vanish. Architecture docs scatter across five tools. AI coding agents make it worse — they ship code in a black box. What was done, why, and how it connects to other work becomes impossible to track after the session ends. And every person now works through their own mix of agents, plans and API keys, so nobody can see how each of them actually works with AI or what it costs.

Specivo fixes this by letting agents work inside the tracker, not outside it. Users plan sprints with help from agents, assign issues to people or agents, and review what was done in a familiar issue tracker UI. Agents create issues, update wiki pages, log time, and manage versions through MCP tools — one config line, no glue code. Every action is tracked, searchable, and connected. For each person, project and feature, Specivo shows which tools and models were used, how much AI money and how much time went into it, and which agent sessions did the work; each release and each sprint shows the AI spend and the time logged on it. Assign tasks to different models, track outcomes, and see which agents deliver quality and which produce slop that humans had to fix.

## Quick start

```bash
git clone https://github.com/specivo/specivo.git
cd specivo
[ -e .env ] || (umask 077; printf 'SECRET_KEY=%s\nPOSTGRES_PASSWORD=%s\nVALKEY_PASSWORD=%s\n' "$(openssl rand -hex 64)" "$(openssl rand -hex 24)" "$(openssl rand -hex 24)" > .env)   # unique secrets, in .env
docker compose up -d
```

Create your first admin user:

```bash
docker compose exec api python -m specivo.cli.admin create \
  --login admin --email admin@localhost --password changeme
```

Open http://localhost:9933 and sign in.

`docker compose` refuses to start until `.env` holds a `SECRET_KEY`, a `POSTGRES_PASSWORD` and a
`VALKEY_PASSWORD`: there are no built-in defaults for them. Keep the key: it signs sign-in tokens and
encrypts stored secrets, so a new one signs everyone out and makes them unreadable. For the
other settings, copy the ones you need from `.env.example` into `.env`, or run `make configure`, which
asks for them and writes the whole file.

To track AI usage, install the reporter on each developer machine
([ai-usage-reporter](https://github.com/specivo/ai-usage-reporter)), point it at your Specivo with
a personal API key, and install its hooks:

```bash
ai-usage init
ai-usage hooks install --tool all
```

Step-by-step self-hosting guide: [Self-host Specivo with Docker](https://specivo.io/self-host-specivo-docker/).

## What's in it

**AI usage and spend** — what each person, project and feature costs in AI, from Claude Code, Codex, Gemini CLI, OpenCode and Hermes Agent, with subscriptions, team seats and API keys, billing accounts that record who pays (the company or the employee), a drill-down from company to session, charts, CSV, REST API and MCP access. See [above](#ai-usage-and-spend-tracking).

**Issues** — hierarchy up to 10 levels (nested set), workflow engine, time tracking, versions, relations (9 types), watchers, bulk operations, custom metadata schemas.

**Wiki** — Markdown, full version history, page hierarchy, one-click revert. Every edit tracked. Cross-linked with issues.

**Hybrid search** — finds things by meaning, not just exact words: the "login flow" you wrote in January and the "auth sequence" you wrote in March turn up together, which keyword search alone cannot do. Full-text via PostgreSQL tsvector, semantic via pgvector embeddings, fused with Reciprocal Rank Fusion. Searches issues, wiki, comments, and attachments. Attachment descriptions are searchable: find that architecture diagram by what it shows, not its filename.

**Link graph** — every link between issues, wiki pages, commits and pull requests, drawn as a graph on each issue, each page and the whole project. **Possibly related** suggests issues and pages whose content is close but that nobody has linked yet; accept one to turn it into a relation or a typed link. Optional **concept extraction** lets the project's own AI provider (a local model works too) find the features, systems and decisions your issues and pages talk about, and joins them in the graph. Agents can walk the same graph over MCP.

**MCP server** — about 90 Model Context Protocol tools. Works with Claude Code, Codex, Hermes Agent, or anything that speaks MCP. Issues, wiki pages, comments, and attachment descriptions become searchable context that agents can pull and update — automatically or on user confirmation. One config line to connect. Tools come in toolsets (`?toolsets=core,planning`) with short descriptions and full help on request, so they take little room in the agent's prompt. Ready-made agent instructions for Claude Code, Codex, and Cursor live in [**specivo-agent-skills**](https://github.com/specivo/specivo-agent-skills).

**Planning** — board, backlog, sprints with burndown, versions, roadmap and recurring tasks. A
[calendar](https://specivo.io/docs/specivo/getting-started/calendar/) per person and per project (agenda, month and week) with
[ICS feeds](https://specivo.io/docs/specivo/getting-started/calendar-feeds/) for your calendar app, and a
[Gantt timeline](https://specivo.io/docs/specivo/projects/timeline/) per project: drag a bar to reschedule, and the dependent
issues move with it after a preview.

**Meetings** — plan a meeting, then [import its transcript](https://specivo.io/docs/specivo/projects/meetings/) from WebVTT, SRT,
WhisperX JSON or plain text. Map speakers to people, play the recording next to the text, redact what
should not stay, and link passages to issues and pages. Decisions and action items keep the passage
they came from. Specivo does not transcribe audio itself; [Specivo Speech](https://specivo.io/speech/)
is a separate self-hosted service that does.

**Knowledge** — a project [glossary](https://specivo.io/docs/specivo/wiki/glossary/), a [decision log](https://specivo.io/docs/specivo/wiki/decisions/)
with who decided what and why, and typed links that record where they came from. Agents can ask for a
context pack: the issues, pages and decisions around a topic, cut to a token budget.

**Custom metadata schemas** — define structured fields per project or issue type. Preset schemas for common workflows. More flexible than static custom fields.

**AI is optional.** Works fine without it. Enable semantic search when you want it, with the multilingual-e5-small model (runs on your CPU, about 100 languages, downloaded once with `make download-model`).

**Single sign-on** — OpenID Connect with Keycloak, authentik, Microsoft Entra ID or any OIDC provider. Several providers at once, accounts created on first sign-in, group and admin mapping, sign-out at the provider and back-channel logout, with a break-glass way back in.

**Security** — every release ships a signed SBOM and VEX statements; agents act through
permission-checked, audited tools and project-limited API keys.

**i18n** — ships with English, Russian, Chinese, French, Spanish and Thai. Per-user language and workspace default. Extensible via `.po` files.

## Moving from another tracker

Bring your projects, issues, history, wiki pages and attachments with you. A separate migration
tool reads the old system and writes an import bundle; Specivo checks the bundle, lets you rehearse
the import, and loads it.

| Moving from | Tool |
|---|---|
| Jira Cloud or Jira Data Center | [jira-migration-tool](https://github.com/specivo/jira-migration-tool) ([docs](https://specivo.io/docs/jira-migration-tool/)) |
| Redmine | [redmine-migration-tool](https://github.com/specivo/redmine-migration-tool) |
| Request Tracker (RT) | [rt-migration-tool](https://github.com/specivo/rt-migration-tool) ([docs](https://specivo.io/docs/rt-migration-tool/)) |

For any other system, [migration-sdk](https://github.com/specivo/migration-sdk) writes the
[bundle format](docs/import-bundle/v1.md) for you. The Specivo side of an import is described in
[Importing from another tracker](https://specivo.io/docs/specivo/install/importing/).

## Tech

- Python 3.14, FastAPI, SQLAlchemy 2.0 async, Pydantic V2
- PostgreSQL with ltree and pgvector (tested and supported on 18 and 19; 15 to 17 may work but are not tested; below 15 does not work), Valkey (Redis protocol)
- Celery for background jobs
- Jinja2, Alpine.js, htmx on the frontend

No Elasticsearch. No external search service. Search runs entirely inside PostgreSQL.

## Development

Needs [uv](https://docs.astral.sh/uv/) and Docker. Node is optional: the frontend bundles are
generated (never committed) and built in a container when `npm` is not installed.

```bash
make install          # dependencies
make dev-up           # dev server with hot-reload, rebuilds frontend bundles on change
make frontend-build   # one-off frontend build (needed for tests that load bundles)
make test-db-up       # test database
make test             # run tests
make lint             # ruff + mypy
make download-model   # embedding model (~487 MB), with the stack running
```

## Documentation

[specivo.io/docs/specivo](https://specivo.io/docs/specivo/)

**For AI agents:** [specivo-agent-skills](https://github.com/specivo/specivo-agent-skills) — drop-in conventions that teach Claude Code, Codex, Cursor, and any MCP client to use Specivo's tools well.

## License

[AGPL-3.0-or-later](LICENSE)
