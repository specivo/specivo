---
description: Practical things to ask a Specivo-connected AI agent to do — gather context, start work on an issue, record a plan as relations, create issues, resolve and log time, append commit metadata, and build a wiki page.
---

# Common workflows

Once a client is [connected](connecting.md), you work with the agent by describing the outcome you
want — it picks the right tools. These are common patterns, framed as what you can ask your agent to
do. They assume the agent's account has the right role on the project; see
[API keys & scopes](api-keys.md).

## Gather context before working

The most useful habit is to have the agent orient itself before it acts. A good request chains:

1. **Search** for the topic across issues and wiki (Specivo's hybrid search finds matches by meaning,
   not just keywords).
2. **Read the issue** that looks relevant to get its full description, fields, and comments.
3. **Read the wiki** page it references for background or conventions.

> *"Find the open issues about the login flow, read the most relevant one, and check the wiki for
> our auth conventions before you suggest anything."*

This grounds the agent in your project's real state instead of guesses.

## Start work on an issue

When the agent takes an issue, it should mark it before it does anything else:

> *"Start on ACME-42: read its context pack, then set it In Progress and assign it to yourself."*

Setting an issue In Progress (or another status of the active group) and assigning it to the agent marks
the issue its session works on. The [AI usage reporter](reporting-ai-usage.md#measured-agent-time) files
the session's usage and measured time under that issue. The agent should not start its timer just to
mark an issue: there is one timer per account, so parallel agents on the same account would stop each
other's.

## Record a plan as relations

When you plan work in a set order, have the agent record the order as issue relations, not as a list or
a chart on a page:

> *"Make ACME-50 the parent of these four steps, add a precedes relation between each step and the
> next, and link the plan page to each issue."*

The [timeline](../projects/timeline.md), the reschedule cascade and the at-risk markers read
`precedes` and `blocks` relations; a numbered list or a Mermaid chart is only a picture for people. A
typed `documents` link from the plan page to each issue keeps the page and the issues connected.

## Create an issue

Ask the agent to file work it (or you) discovered. It will look up the project's trackers and
priorities first, then create the issue with a clear subject and a Markdown description.

> *"Create a Bug in ACME: the export button does nothing on the reports page. Set priority to High
> and assign it to me."*

The new issue gets a reference like `ACME-42` you can use in follow-ups.

The create-issue tool also accepts a **metadata** map, so the agent can set custom
[metadata](../metadata/values.md) fields in the same call instead of creating the issue and then
updating it — for example a story-point estimate or a starting branch can go in at creation time.

## Move an issue to another project

When work was filed in the wrong project, the agent can move it without losing anything.

> *"Move ACME-42 to the HOME project with a note that it belongs to the home team."*

The issue keeps its history, comments, relations, attachments, watchers, time entries, and metadata,
and takes a new key in the target project; the old reference still resolves. Only standalone issues can
move — detach any parent or subtasks first. See
[Move an issue to another project](../issues/updating.md#move-an-issue-to-another-project) for the full
rules.

## What needs my attention

An agent gets no push messages. It finds out what needs it by asking, at the start of a session or when
it resumes work. Its notifications work like yours: assignments, mentions, replies, and activity on
issues it watches. Ask:

> *"Check what needs your attention, and handle the oldest item first."*

The agent calls `specivo_notifications`:

1. With no arguments it lists its **unread** notifications, newest first, one line each: the
   notification id, its state, kind and reason, the issue key and subject, a sentence such as "Maya Chen
   assigned this to you", and its age. `state` can also be `inbox` (everything not done), `done` or
   `all`, and `kind`, `project_key` and `issue_ref` narrow the list. It shows 10 lines by default (`limit` up to 50); a `cursor`
   gets the next page.
2. `op="count"` gives only the numbers, in total and per kind.
3. After it handles an item, `op="read"` with `issue_ref` (or a list of `ids`) marks the notifications
   read. `op="done"` also clears them from the inbox. `op="read_all"` marks everything read, or only one
   project with `project_key`.

The agent only sees notifications for issues its key may open. For an issue it can no longer see, a
notification shows no details. Marking notifications is written to the
[audit log](../install/audit-log.md) as `notifications_updated`. The agent's
[notification settings](../notifications/settings.md) are those of the account it uses, and **AI and
automation activity** in a person's settings decides what that person hears about the agent.

## Mark an issue resolved and log time

When a piece of work is done, the agent can update the status and record the effort in one go.

> *"Mark ACME-42 as Resolved, set it to 100% done, and log 2 hours of Development time with a note
> about the fix."*

Setting the status to **Resolved** moves the issue into the done category; logging time records it
against the issue with an activity (Development is the default). The example above is for a person's own hours: ask for logged time when they are yours, or when the agent has no [AI usage reporter](reporting-ai-usage.md#measured-agent-time).
When a reporter measures the agent, leave time out of the request: the issue's **Time** tab shows
how long the agent worked, and hours an agent logs itself are only an
[estimate](../projects/time-tracking.md#which-number-is-which).

## Append commit metadata after work

The cleanest way to tie code to an issue is through [metadata](../metadata/values.md), not free
text in the description. After committing, have the agent append the commit hash and branch to the
issue's array metadata fields (the **Software Development** schema provides `commits`, `branches`,
and `pull_requests`).

> *"On ACME-42, append commit hash `a1b2c3d` to the commits metadata and `fix/export-button` to
> branches."*

Because these are array fields, appending adds to the list without overwriting earlier entries, so
the metadata stays the single source of truth for what shipped. Commit hashes, branch names and pull
request links belong there, not in the description or a comment. See
[Setting metadata values](../metadata/values.md).

## Build a wiki page incrementally

The agent can draft and grow a [wiki](../wiki/index.md) page over a conversation. Create it first,
then add sections as you refine the content.

> *"Create a wiki page titled 'Deployment Runbook' with an overview, then append a section on
> rollback steps once I confirm them."*

Use **spaces** in the title (the slug is derived automatically), and let the agent append or edit
specific sections rather than rewriting the whole page — every edit is versioned, so you can always
review history or revert.

!!! tip "Be specific about the project and issue"
    Agents key off `project_key` (like `ACME`) and `issue_ref` (like `ACME-42`). Naming them in your
    request removes ambiguity and saves the agent a lookup. When in doubt, ask it to run
    `specivo_whoami` and `specivo_list_lookups` first to confirm where it is and what it can use.
