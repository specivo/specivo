---
description: What a project is in Specivo — its key, identifier, parent nesting, visibility, color, the member roles, project status, and the overview area.
---

# Projects

A **project** is the container that holds a body of work: its issues, its [wiki](../wiki/index.md),
its [versions](versions.md), its [sprints](sprints.md), and a member list with roles. Every issue,
wiki page, and time entry belongs to exactly one project. Most of what you do in Specivo happens
inside one.

![The projects list](../../assets/img/projects-list.webp)

## What defines a project

| Field | What it holds |
|---|---|
| **Name** | The human-readable title, shown in lists and headers |
| **Key** | A short **uppercase** prefix like `ACME` that brands every issue (`ACME-1`, `ACME-42`). An administrator can rename it; see [Renaming a project key](#renaming-a-project-key). |
| **Identifier** | The URL slug used in links, e.g. `/projects/acme/` |
| **Parent** | An optional parent project, so you can nest related projects under one umbrella |
| **Visibility** | **Public** (anyone who can reach the site can read it) or **private** (members only) |
| **Color** | A color used to tint the project in lists and badges so it's easy to spot |

The **key** is the part you'll type and paste most. Once people learn that `ACME-42` is an issue in
the ACME project, that reference works everywhere — in chat, in commit messages, and in
[search](../issues/finding.md).

### Renaming a project key

An administrator can rename a project's key, for example from `OLD` to `ACME`, through the REST API:
`POST /api/v1/admin/projects/OLD/rename/` with `{"new_key": "ACME"}`. Every issue in the project is
re-keyed, so `OLD-12` becomes `ACME-12`. Old references keep working and lead to the issue under its
new key: links to `/issue/OLD-12/`, `OLD-12` written in descriptions and comments, and `OLD-12` in
commit messages. The old key stays reserved for this project, so no other project can take it.

### Modules

The **Modules** tab of the project settings switches the project's areas on and off, such as the
wiki. Switching a module off hides its content from everyone, administrators included, wherever it
would show. For the wiki that means its pages, their attachments, snippets and counts leave
[search](../issues/finding.md) (keyword, semantic and the `specivo_search` MCP tool), the
dashboard, the project list, the link graph and the unresolved-links report, and the wiki pages
answer *Permission denied*. The files of a wiki page and of its comments can no longer be downloaded
either, and the same holds for the files of a page in the trash until it is restored. Nothing is
deleted: switch the module back on and the pages show again at once, with no reindexing. The
**meetings** module works the same way for [meetings](meetings.md), and the **conversations** module
for recorded chats.

The **Issue tracking** module works the same way for issues. With it off, the project behaves as if
it had no issues: the issue list, the new-issue page and every issue page answer *Not found*, REST
and MCP issue lists and search return nothing, the files of its issues and comments cannot be
downloaded, and creating an issue is refused. Imports and recurring tasks are not affected.

## Member roles

People join a project with a **role** that decides what they can do there. Specivo ships with four:

| Role | For | Can do |
|---|---|---|
| **Manager** | Project leads | Everything (**Full access**): settings, members, versions, sprints, and all issue, wiki, time and AI usage actions |
| **Developer** | People doing the work | View, create and edit issues, comment, link issues, create and edit wiki pages, log time and AI usage |
| **Reporter** | Stakeholders and requesters | View and create issues, comment, read the wiki |
| **Agent** | Automation and API/[MCP](../ai-agents/index.md) accounts | The issue work of a Developer, reading the wiki, logging time and AI usage |

None of the default roles except Manager can delete issues or wiki pages, manage versions, sprints
or recurring tasks, or change the project's settings and members.

These are starting points. An administrator can change what each role allows, rename it, add new
roles (for example a Developer who may also delete wiki pages) and delete roles nobody uses, under
**Administration → Roles**. Roles are global: a change applies in every project that uses the role.
See [Roles and permissions](../install/roles.md). Changes to the default roles are kept across
restarts and upgrades. (Before 0.14.0, Developer could only read the wiki; an install whose
Developer role was never changed gets **Create and edit wiki pages** on upgrade.)

The **Agent** role exists for AI assistants and automation. Teams usually create a dedicated service
account, give it the Agent role on the projects it should touch, and issue it an API key. See
[AI agents & MCP](../ai-agents/index.md).

A fifth role, **Automation**, is not offered when adding members: it is the role the built-in
**Git** account gets by default (a manager may pick another) when a project turns on
[merge automation](../integrations/repositories.md#merge-automation) for a connected repository.
The built-in **Non member** role is what signed-in users get on public projects they are not a
member of.

### Adding members

Open **Settings → Members**, choose a role, type a name in the **Add Member** field and pick the
user or group from the suggestions, then select **Add**. A member must be an existing user or group, so
a name you typed but did not pick from the list is not added, and the form tells you so. When nobody
matches, the list says so. Administrators also get **Create user "…"**, which opens the New User form
with the typed name filled in; the new account is selected afterwards, so only the role and **Add** are
left. A manager who is not an administrator is told to ask an administrator to create the account.

!!! note "Membership is per project"
    A person can be a Manager in one project and a Reporter in another. Who holds which role is set on
    each project; what a role allows is the same in every project.

### What a role can see

Besides its permissions, each role has three visibility settings, which an administrator sets on the
role's page under **Administration → Roles** (see [Roles and permissions](../install/roles.md#visibility)):

| Setting | Values | Default |
|---|---|---|
| **Users visibility** | **All active users**, or **Members of visible projects** — the person themselves plus everyone who is a member (directly or through a group) of a project they can open | All active users |
| **Time entries visibility** | **All time entries** in the project, or **Own time entries** only | All time entries |
| **AI usage visibility** | **All AI usage** in the project, or **Own AI usage** only | Own AI usage (the built-in Manager role: All AI usage) |

*Users visibility* limits the people a member can find in user pickers (for example when adding
a project member or typing a name) and in an issue's watcher list. *Time entries visibility*
limits the project's Time area, an issue's time tab and its logged total, a version's logged total
and the dashboard's agent activity. Restricting time is the usual setup for
contractors on a billable project: they log and see their own hours and nobody else's.

Time entries visibility only matters for roles that have the **View time entries** permission;
a person whose roles in a project lack it sees no time there at all, not even their own.

*AI usage visibility* works the same way for AI usage entries (the tokens and spend of people's
AI coding tools) and only matters for roles with **View AI usage**, with one difference: everyone
always sees the AI usage logged in their own name, and which account logged it, whatever their
roles. A role set to **All AI usage** shows each person's usage and spend in the project, so only
give it to the people who should see that, such as project leads; the default shows people their
own usage only. Entries on issues someone cannot see stay hidden from them unless the entries are
their own.

The AI usage permissions are **View AI usage**, **Log AI usage** (log your own usage in the
project), **Edit any AI usage entry** (edit or exclude anyone's entries), and **Log AI usage for
others**, which a shared service account needs to log usage for the people it reports for; those people must
be active members of the project. Usage that belongs to no project can be logged by anyone for
themselves, and by administrators for others. Moving someone else's entry to another project needs
the same on-behalf permission in that project. The built-in roles get: Manager all four, Developer
and Agent view and log, Reporter view.

When someone holds several roles, the **widest** setting wins: one role with
*View time entries* and *All time entries* on a project is enough to see every entry there, whatever
their other roles say.
For users, any role on any of their projects with *All active users* is enough; a person without
any project role follows the built-in **Non member** role. Administrators always see everything.

### Similar issue suggestions

The **General** tab of a project's settings has a **Suggest similar issues on the new issue form**
box, ticked by default. While someone types the subject of a new issue, the form lists issues of
the project with a similar subject (see [Similar issues](../issues/creating.md#similar-issues)).
Untick it to turn the list off for this project. When an administrator has turned the suggestions
off for the whole instance, the box has no effect and says so.

### Metadata keys in the link graph

The **General** tab also has **Metadata keys in the link graph**, a comma-separated list of
[metadata](../metadata/index.md) keys, `component` by default. Each value of these keys becomes a
node in the project's link graph, so an AI agent can list everything in one component (see
[Navigating the link graph](../ai-agents/capabilities.md#navigating-the-link-graph)). You can list
up to 10 keys; leave the field empty for none. Only people who can manage the project see it.

### People in the link graph

By default the only person in the link graph is an issue's assignee. **People in the link graph**,
also on the **General** tab, adds more, one box each, all off by default:

- **Issue authors**: the person who created an issue;
- **People who commented on an issue**;
- **Wiki page editors**: everyone who saved a version of a page;
- **People who logged time on an issue**.

Each box you tick connects people to the issues and pages they worked on, with the number of
comments, versions or time entries. AI agents can then list what a person worked on and ask who
knows about an issue, a page or a topic (see
[Who knows about it](../ai-agents/capabilities.md#who-knows-about-it)). People only ever see what
they could open anyway: a private note counts only for those who may read it, time entries only for
those who may view them, and signed-out visitors see no people at all.

Only a person who can manage the project can switch a box on; an API key may only switch boxes
off. Every change is recorded in the security audit log.

A fifth kind, **meeting speakers** (`meeting_speaker`), connects the people who spoke in a meeting's
transcript to the meeting. It has no box on this tab yet: set it through the REST API, in the
project's `graph_people_edges` (see
[Meetings in the link graph](meeting-passages.md#meetings-in-the-link-graph)). A sixth,
`conversation_speaker`, does the same for the users who wrote in a chat, and is set the same way.

### Concept extraction (AI)

A project can let an AI model read its issues and wiki pages and list the **concepts** they talk
about: features, external systems, decisions and terms. Each concept becomes a node of the link
graph, joined to every issue and page that mentions it, so an AI agent can ask "what mentions the
billing gateway?" (see [Concepts](../ai-agents/capabilities.md#concepts)). It is off by default,
and it uses the project's own AI provider: no content is sent anywhere unless you set one up.

![The Concept extraction (AI) card](../../assets/img/project-settings-concepts.webp)

The **Concept extraction (AI)** card on the **General** tab has:

- **AI provider** (instance administrators only): the **Base URL** of an OpenAI-compatible API, the
  **Model**, a **Provider name** used to price the usage, and an optional **API key**. A local
  server such as Ollama, vLLM or LM Studio works too (for example `http://ollama:11434/v1`), so an
  air-gapped install keeps everything on its own network. The project's content, private issues
  included, is sent to this provider and to no other. The key is stored encrypted and is never
  shown again; leave the field empty to keep it (it is dropped when the URL moves to another
  server). Setting the provider needs an administrator signed in; an API key cannot change it.
  **Remove AI provider** also switches the extraction and the automatic
  [suggestions in chats](../integrations/client-requests.md#suggestions-of-an-ai) off. Setting or removing a provider is
  recorded in the audit log. Project managers see only the provider's server, not the full URL.
- **Extract concepts with this AI provider**: the switch. It needs a provider and the *Manage
  project* permission. The nightly runs are logged as AI usage of whoever switched it on, as long
  as they are active and may still manage the project; otherwise nothing runs until someone
  switches it on again.
- **Confidence threshold** (0.6 by default): the model says how sure it is of each mention. Mentions
  below the threshold are shown only as suggestions.
- **Issues and pages per run** (50 by default, at most 500).
- **Run now** queues a run at once (at most once every 10 minutes per project); its usage is logged
  in the name of whoever clicked it. Otherwise a run happens every night.

Each run sends only the issues (subject and description, not comments) and wiki pages whose text
changed since they were last sent, at most the first 12,000 characters of each, and at most the
number per run you set; the rest waits for the next run. An issue or page whose calls failed three
times is not sent again until its text changes. Every call is recorded as
[AI usage](ai-usage.md) of the tool `specivo-concepts` on the project, so its cost shows in the
[AI spend reports](ai-spend-reports.md). A concept keeps, for every mention, the passage of the text
it was found in and the model's confidence.

The model's answer is treated as data: it must be JSON of a fixed shape, names and passages are
limited in length, and a mention whose passage is not copied word for word from the text is
dropped. Instructions written in an issue or page are never followed.

You see a concept only when you can open at least one issue or page that mentions it, so a concept
found only in a private issue stays hidden from everyone who cannot see that issue. While the
extraction is switched off, its concepts are hidden. Through the API: `PATCH /api/v1/projects/<KEY>/`
with `concept_extraction`, `concept_confidence_threshold` and `concept_extraction_run_limit`;
`GET /api/v1/projects/<KEY>/concept-extraction/` and `POST .../concept-extraction/run/`;
`PUT`/`DELETE /api/v1/projects/<KEY>/ai-provider/` for administrators. An administrator can also run
`python -m specivo.cli.extract_concepts --project ACME` in the API container.

### Reporting currency

Money reports for a project, such as AI spend, are shown in the instance's reporting currency. To
use another one for this project, open the **General** tab of its settings, pick a currency under
**Reporting currency** and click **Save**. **Instance default** follows the instance setting again.
Only currencies an administrator has enabled are offered; see
[Currencies and the reporting currency](../install/currencies.md). Changing it needs the *Manage
project* permission and is recorded in the audit log.

### Who pays for AI usage

The **General** tab also has **Who pays for AI usage**: *The employer*, *The employee* or *Not
set*. It decides the payer of [AI usage](ai-usage.md) logged on the project when no
[billing account](../install/ai-billing-accounts.md) does, for example usage from a tool that
reports no route and no account. Changing it updates the usage already logged that took the
default; usage an account decided keeps its payer. Changing it needs the *Manage project settings*
permission and is recorded in the [audit log](../install/audit-log.md#ai-billing-accounts). Through
the API it is the project's `ai_usage_payer_default` (`employer`, `employee` or `none`).

![The General tab with Who pays for AI usage](../../assets/img/project-settings-payer.webp)

### Public projects and search engines

A public project that an administrator opts in to anonymous access can be read without an account
while the instance's anonymous access switch is on. Visitors can also search it, with the same
hybrid search as everyone else, within a per-address limit (see
[Search rate limits](../install/configuration.md#search-rate-limits)). Its project page, issue list,
issues and wiki pages can also appear in search engines, but only when an administrator turns on
**Let search engines index public pages** under **Administration → Settings → Anonymous access**
(off by default). Private issues and comments, and every page of a project that is not opted in,
are never indexed. See [Search engines](../install/configuration.md#search-engines) for what is
listed in `robots.txt` and `/sitemap.xml`, and how to keep one public project out.

### Search impressions

When the instance stores search impressions (`SEARCH_IMPRESSIONS_ENABLED`, see
[Configuration](../install/configuration.md)), each search by a signed-in person or agent keeps the
ids, ranks and scores of the results it returned, and which of them the searcher opened. An
administrator replays them offline to compare embedding models or ranking settings
(`make eval-search`). No titles, snippets or query text are kept with them, and they are deleted
after `SEARCH_IMPRESSION_RETENTION_DAYS`.

A project decides whether its items are stored, with its `search_impressions` setting (REST API,
`PATCH /api/v1/projects/{key}/`): `true` stores them, `false` never does, and `null` follows the
project's visibility: a public project stores them, a private one does not. The project detail
returns the setting and `search_impressions_effective`, whether its items are stored now. A search
over several projects keeps only the results of the projects that allow it. Only a person signed in
can make a project start storing impressions (through an API key that is refused), and each change
is audited as `project_search_impressions_changed`.

## Project status

A project is in one of three states:

- **Active** — the normal state; the project is open for work.
- **Closed** — work has wound down. The project stays fully readable, but it's marked as no longer
  active so it drops out of the day-to-day view.
- **Archived** — kept for the record. The project is preserved but tucked away.

## The project overview

The **overview** is the project's home page. It pulls together the project's name, description, and
quick links to its issues, [roadmap](versions.md), [sprints](sprints.md), [wiki](../wiki/index.md),
and time, so you can see the shape of the project at a glance and jump to the area you need.

![A project overview](../../assets/img/project-overview.webp)

From here you typically branch out to:

- [Versions & roadmap](versions.md) — group issues toward releases and watch progress.
- [Sprints](sprints.md) — plan and run time-boxed iterations.
- [Recurring tasks](recurring-tasks.md) — patterns that generate issues automatically on a schedule.
- [Time tracking](time-tracking.md) — log hours and read reports.


## Deleting a project

Instance administrators can permanently delete a project through
`DELETE /api/v1/projects/<key>/`. Move or delete its subprojects first,
and clear every [legal hold](../install/configuration.md#legal-hold) on its chats and meetings.
The project disappears from its pages, lists and search when the request
succeeds. The worker removes its data in batches and releases the key when
the purge finishes. In **Admin → Projects**, **Projects being deleted**
shows when deletion was requested, the last attempt, how many attempts
ran, how many rows the worker removed and the last error. The worker retries
unfinished purges, starting with projects it has never tried or tried
least recently. The audit log records who started the purge and the final counts.
