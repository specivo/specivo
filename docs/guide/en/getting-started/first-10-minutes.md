---
description: A guided happy path through Specivo — sign in, find your project, open and comment on an issue, and run your first search.
---

# Your first 10 minutes

This page walks you through the everyday happy path. It assumes someone has already
[installed Specivo](../install/index.md) and given you a sign-in.

## 1. Sign in

Open your team's Specivo URL and sign in with the username (or email) and password you were given.

![The Specivo sign-in screen](../../assets/img/login.webp)

After signing in you land on your **dashboard** — a personal overview of what needs you, what your
agents are doing, and recent activity across your projects.

![The dashboard after signing in: the attention tiles, the Agents working now card with three active sessions, and the top of the AI spend and agent time card with the Agent hours tile](../../assets/img/dashboard.webp)

From the top, the dashboard shows:

- **Needs your attention** — counts of open issues assigned to you, issues that need your feedback,
  and blocked and overdue issues. Select **My open issues** to jump to the list further down.
- **AI spend & agent time** — shown to administrators and to people who can see everyone's AI usage in a
  project. Switch between **Today**, **7 days** and **This month** to see actual spend next to the
  API-equivalent value, leverage, tokens, **agent hours** and people's hours. Agent hours are the
  [measured agent time](../projects/ai-spend-reports.md#agent-hours-and-wall-clock), plus the time agents
  logged on issues that have no measured time (*partly estimated*); people's hours leave out time that
  agents logged. **Full spend report** opens the [spend report](../projects/ai-spend-reports.md). See
  [AI usage](../projects/ai-usage.md).
- **Agents working now** — the active [agent sessions](../ai-agents/capabilities.md#agent-sessions) of your
  own API keys (administrators see every session): the account, the client, how many subagents it has,
  the issue it works on, when it started and its last activity. Agent accounts
  that are members of a project you can open are listed too, and a session's issue is shown only when you
  can see that issue. A session closes after a period without activity, and a session that has ended is
  no longer counted or listed. Under **Assigned to agents** the card lists the open issues assigned to
  agent accounts, most recently updated first, each linking to the issue's **Agents** tab.
- **My open issues**, **Release tracking**, **Sprint**, **Projects** and **Recent wiki**.
- **Recent activity** — consecutive events by the same person or agent on the same issue are grouped into
  one row that you can expand. Filter the feed by **All**, **Agents** or **People**. An administrator can open the feed of one account from **Admin → Users**; **Show everyone** clears that.

![The Agents working now card with Assigned to agents](../../assets/img/dashboard-agents.webp)

Every block covers all the projects you can open.

## 2. Open your project

Use the **Projects** item in the left sidebar to open the project you work in. The
project **overview** shows its issues, wiki, roadmap, and members. See [Projects](../projects/index.md).

## 3. Find an issue

Open the **Issues** list for your project. Every issue shows its key (like `ACME-42`), subject, tracker,
status, priority, and assignee. Click any row to open the issue.

On the issue page you can read the description, see its [relations](../issues/relations.md) to other
issues, scroll the comment history, and view [attachments](../issues/attachments.md) and
[metadata](../metadata/index.md).

## 4. Leave a comment

On an issue, scroll to the comment box, write an update in Markdown, and post it. Mention a teammate with
`@username` to notify them. Your comment joins the issue's permanent history. See
[Comments & reactions](../issues/comments.md).

## 5. Change the status

When you start work, set the issue's status to **In Progress**; when you finish, set it to **Resolved**.
You can also nudge the **% done** and reassign the issue. See
[Updating & editing issues](../issues/updating.md).

## 6. Create an issue

Spotted something that needs doing? Click **New issue**, pick a tracker (Bug, Feature, Task, or Support),
write a clear subject, and save. That's the whole minimum. See [Creating an issue](../issues/creating.md).

## 7. Search

Press <kbd>⌘K</kbd> (<kbd>Ctrl+K</kbd> on Windows/Linux) anywhere and type. Specivo searches issues, wiki pages, comments, and attachment
descriptions together, by keyword *and* meaning. See [Finding issues](../issues/finding.md).

---

!!! tip "What next?"
    - Skim [Core concepts](core-concepts.md) so the vocabulary clicks.
    - Learn the [interface layout](navigating.md).
    - When you're ready for AI assistance, set up the [MCP server](../ai-agents/index.md).
