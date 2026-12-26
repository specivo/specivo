---
description: Time tracking in Specivo — log hours against an issue or project with an activity, track estimate versus spent, and read the project Time area.
---

# Time tracking

Specivo lets you **log time** against the work you do — hours spent on an issue or a project, tagged
with the kind of activity. Logged time rolls up into reports so you can see where effort goes and
compare it against your estimates.

## Who can do what

Three role permissions control time tracking in a project:

| Permission | Allows |
|---|---|
| **View time entries** | Reading time: the project's Time area, an issue's time tab and logged total, a version's logged total. Without it you see no entries, not even your own. |
| **Log time** | Logging time, by hand or with a timer, and editing or deleting your own entries (as long as you can see them). |
| **Edit any time entry** | Editing or deleting anyone's entries in the project. |

Out of the box, **Manager** has all three, **Developer** and **Agent** can view and log time, and
**Reporter** and the built-in **Non member** role have none. Without *Edit any time entry*
you can still edit or delete your own entries, as long as you have *Log time* in the project. Administrators
can do everything. Buttons you can't use (*Log Time*, the log-time form on an issue, edit controls)
are hidden. An AI agent that works for a person needs that person's permission as well, also to edit
or delete an entry (see [API keys](../ai-agents/api-keys.md#use-a-dedicated-service-account)).

## Log time against an issue

Open the issue and add a time entry: the number of **hours**, the **date**, an **activity**, and an
optional comment. Logging against an issue is the common case, because it ties the effort to a
specific piece of work. You can also log time at the project level for work that doesn't map to one
issue.

### Activities

Every entry is tagged with an **activity** so reports can break effort down by type:

| Activity | For |
|---|---|
| **Development** | Writing and changing code — the default |
| **Design** | UI, UX, and design work |
| **Testing** | QA, test writing, verification |
| **Meetings** | Planning, standups, reviews |
| **Support** | Helping users, answering requests |

**Development** is selected by default, so the common case is one click less.

## Time it with a timer

Instead of adding up the hours yourself, let a timer count them. Open the issue and choose
**Start timer** next to its key (you need *Log time* in the project). If no timer was running, the
issue page shows **Timer started.** once. Choose **Dismiss** to close the notice.

You have one timer at a time:

- While it runs, the header shows the issue key and the elapsed time on every page, and the issue
  page says *Timer running*. Click the timer in the header to see the issue and its title.
- **Stop & log** asks for the **activity** (the default one is preselected) and an optional
  comment, then writes the time entry on the issue, for today. The elapsed time is rounded to the
  hundredth of an hour, and a timer left running is capped (at 12 hours unless your administrator
  changed it) and marked so in the comment.
- **Discard** drops the timer without writing anything.

If a timer already runs on another issue when you choose **Start timer**, Specivo asks first: **Log
it and start** writes its time with the default activity, **Discard it and start** throws it away,
then the new timer starts. To log the old one with another activity or a comment, stop it from the
header first.

A running timer is checked again when you stop it or start another one: if you have lost the right
to log time on its project or issue in the meantime, the timer is discarded and no time is written.
After **Log it and start**, a short notice on the issue page says what happened to the old timer:
how many hours were logged on which issue, or that it was discarded. If you can no
longer see the issue, the header still shows its key but not its title.

AI agents can drive the same timer through the `specivo_timer` tool (see
[What an agent can do](../ai-agents/capabilities.md)).

## Log time from a commit

When your project has a [repository integration](../integrations/repositories.md) with commit
commands and time logging turned on, a commit message can log time too: `ACME-12 @1h30m` (also
`@2h`, `@90m` or `@1.5h`) logs that time on ACME-12 for the commit's author, with the default
activity, dated on the commit day. The author is the Specivo account whose verified email wrote
the commit, and they need *Log time* in the project (an AI agent working for a person needs that
person to have it too). The time goes right after the issue key, on
the same line; zero is ignored, and more than 24 hours for one issue in one commit is cut to 24.
See
[Commit commands](../integrations/repositories.md#commit-commands).

## Time logged by agents

Every time entry records how it was written, and that never changes when the entry is edited:

| How | Marked as |
|---|---|
| In the web UI: the log-time form, a timer stopped there | Logged by a person |
| By a [commit command](#log-time-from-a-commit) | Logged by a person, marked **Commit** |
| By an [importer](../install/importing.md) | Logged by a person (imported) |
| Through the REST API with an API key | **API** |
| Through an MCP tool (`specivo_log_time`, `specivo_timer`) | **Agent** |

An entry is **logged by an agent** when it came through MCP or an API key, or when its user is a
service account, even though agents usually work under a person's account. Imported entries are
always people's time, also those the import attributes to its own account because the original
author is unknown. Such entries carry a
badge in the time lists and on the issue's **Time** tab: **Agent**, or **API** for a person's own
API key, followed by the client that sent it when Specivo knows it (for example *Agent ·
claude-code*). A timer belongs to whoever stops it: started by an agent and stopped by you in the web
UI, it is yours. Deleting an API key keeps the mark; only the client name goes. A person's time logged
by a commit command carries a **Commit** badge. A commit by an agent's account logs agent time,
with the **Agent** badge.

**Spent hours are people's hours.** The issue sidebar's *Time Logged*, the **Time** tab total and the
totals of a version and a sprint leave out the hours agents logged and show them separately as
*agents (logged)*: agents' own estimates of their time are often far off and must not inflate the
work people did.

The **Logged by** filter on the time lists shows everyone, only people or only agents. The total at
the top shows people's and agents' hours separately when both are present.

Entries written before Specivo recorded their source all count as `manual`, also the ones agents logged
with `specivo_log_time` or a timer under a person's account. Administrators can mark those from the
[security audit log](../install/audit-log.md): see
[Upgrading to 0.16.0](../install/upgrading.md#time-entries-logged-by-agents-before-0160). Hours, dates,
comments and authors are never changed.

Time logged by commit commands before 0.19.0 is `manual` too: the history does not say which
entries came from a commit.

Over the REST API every time entry has `source` (`manual`, `api`, `mcp`, `import` or `commit`),
`agent_logged` and `client_name`, and a project's list takes the filters `source` and
`agent_logged=true|false`.

### Which number is which

Three kinds of time are kept apart. People's hours are never mixed with agent time, and an estimate is never added to measured time on the same issue:

| Kind | Where it comes from | Shown as |
|---|---|---|
| **People's hours** | Time entries a person logs: the form, a timer, a commit command, an import | *Time Logged*, the Time tab total, version and sprint totals, the dashboard's people hours |
| **Measured agent time** | The [AI usage reporter](../ai-agents/reporting-ai-usage.md#measured-agent-time) (0.6.0 or later) reads the agent's own logs and sends how long it worked | The **Agent time (measured)** block on the Time tab, *Agent time* on the AI usage tab, *agent hours* and *wall clock* in the spend reports |
| **Agent-logged estimates** | Time entries an agent wrote itself with `specivo_log_time` or `specivo_timer`, through an API key, or under a service account | *Logged by agents (estimate)*, and *agents (logged)* beside people's hours |

An agent session's page shows more figures; only one of them is the agent's working time:

| On the session page | What it is |
|---|---|
| **Started**, **Last activity**, **Ended** | The first and last work of the session on the issues you can see, and when its connections to Specivo ended: not how long the agent worked |
| **Agent time (measured)**: **Wall clock** and **Agent time** | The measured agent time of the session's usage, by the rules above |
| **Tool time**, and the chips and times under *On the agent's machine* | Time inside tool runs only, without the model's thinking and writing |
| **Outside tool runs, roughly** | The rest of the agent time: mostly the model thinking and writing |
| The timeline bar | The reported active spans, thinking included |
| A subagent's **Agent time** | *about N min*: the length of its reported spans; its measured active time with [reporter 0.10.0](../ai-agents/capabilities.md#time-tokens-and-cost-of-a-subagent) |

An agent cannot see a clock, so what it logs by hand is a guess. When the reporter measures an
agent, the agent does not need to log its time at all. An agent without a reporter, such as a remote
agent, can still log time: those hours stay visible as estimates and count as agent time only where
there is no measured time: on the issue, or in the project for an entry without an issue.

### Measured agent time on the Time tab

![The Time tab of an issue with the Agent time (measured) block, entries logged by an agent and the People and Agents (logged) totals](../../assets/img/issue-time-agent.webp)

When agents report their usage with the [AI usage reporter](../ai-agents/reporting-ai-usage.md#measured-agent-time),
Specivo also knows how long they actually worked, and the issue's **Time** tab shows it in an
**Agent time (measured)** block above the entries:

- **Wall clock**: how long the issue was worked on. Time when several agents worked at once counts
  once.
- **Agent time**: the time of every agent added up. Two agents working in parallel for an hour are
  two hours.
- **Sessions**: how many agent sessions the measured time comes from.

An issue with sub-issues counts the sub-issues you can see too; **This issue only** switches that
off. *Partly measured* means some of the usage has no measured time (for example from a tool that
does not measure it yet); that usage is never counted as zero. *Of the usage you can see* means
other people's usage is on the issue that your role does not show you.

Below, **Logged by agents (estimate)** lists the hours agents logged as time entries on the issue.
They count as agent time only on issues without any measured time (*counted, no measured time*);
where measured time exists they are shown but *not counted*, so nothing is counted twice.

Measured time is part of AI usage, so the block follows the AI usage permissions, not the time-entry
ones: you see it when you may view or log AI usage in the project, and it counts only the AI usage
entries you may read. The same two numbers are on the issue's **AI usage** tab.

## Estimate versus spent

Issues carry an **estimate** — estimated hours, with an original and a remaining estimate — alongside the
time actually **logged**. Comparing the two tells you whether a piece of work is on track: an issue
estimated at 8 hours with 12 logged and still open is a signal worth a look. See the full field set
in [What is an issue?](../issues/index.md).

All three are set by hand, in hours and minutes, in the issue sidebar or the edit form, by anyone who
may edit the issue. The **original estimate** keeps what was first planned while the estimate moves; the
**remaining estimate** is the work left, and logging time does not lower it. The issue's **Time** tab
totals the logged hours next to all three.

## The Time Entries page

**Time Entries** in the sidebar lists the time entries of every project in which you may read time
entries, newest first, with a **Project** column. Narrow the list with the **Project**, **User** and
**Issue** filters: each is a search field that offers only the projects, people and issues you may
see. A project's own **Time** area has the same **User** and **Issue** filters, and an **All projects**
button that opens this page for the project. The **Issue** column shows the issue's key and subject and
links to it. The total at the top covers every entry that matches the filters, not only the page you
are on, and long lists are paged.

![The Time Entries page listing entries of all projects, with the project, user, issue, date and Logged by filters, split totals for people and agents, and an Agent badge on entries logged by an agent](../../assets/img/time-entries-all.webp)

## The project Time area

Each project has a **Time** area that lists time entries and rolls them into reports — totals by
activity, by person, and over a date range — so a [Manager](index.md) can see how effort is spread
across the project.

!!! note "Who sees whose time"
    By default everyone with **View time entries** sees every entry. A role set to **Own time entries**
    (see [What a role can see](index.md#what-a-role-can-see)) sees only the hours its holder logged —
    in the Time area, on issues, in version totals and in reports. A person with several roles gets
    the widest setting among them.

    Time logged on an issue you cannot see, such as someone else's private issue, is left out
    everywhere: from the lists, and from every total, so the numbers never
    reveal work on hidden issues. Time logged on the project itself, without an issue, is not
    affected. Your own entries always stay visible to you, even on an issue you can no longer see.

![The time entries of a project with the total split into people and agents (logged), the Logged by filter and an Agent badge on agent entries](../../assets/img/time-entries.webp)
