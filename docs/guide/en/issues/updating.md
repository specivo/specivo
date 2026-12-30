---
description: How to edit an issue in Specivo — change status, reassign, edit the subject or description, set % done, and update fields. Every change is recorded in history.
---

# Updating & editing issues

Issues change as work moves forward. You can edit almost any field on an issue at any time, and
Specivo keeps a record of what changed.

![Editing an issue](../../assets/img/issue-edit.webp)

## Change the status

The most common update is moving an issue along its lifecycle. Set the status to **In Progress** when
you start, and to **Resolved** when you finish. Resolving an issue sets **% done** to 100
automatically. See [Statuses & workflow](statuses-workflow.md) for the full set of statuses and how
they drive the board.

### When no wiki page documents the issue

When you change the status in the issue's sidebar to a resolved or closed one, Specivo may show
*No wiki page documents this issue.* under **Status**. It does so only when:

- the issue would be listed under **Resolved issues without documentation** on the project's
  [Knowledge health](../wiki/history-linking.md#knowledge-health) page: its tracker needs
  documentation (**Feature** unless changed), and no wiki page links to it or mentions it;
- the issue was not resolved or closed already, and the finding was not dismissed;
- you can read the project's wiki;
- the project has **Show a documentation hint when an issue is resolved** on (the default).

The hint offers two actions:

- **Link a page**: pick a wiki page and click **Add link**. The page gets a **Documents** link to the
  issue. That needs *Manage wiki*; without it, the hint says why the link was refused.
- **Documentation not needed**: hides the hint and removes the issue from the Knowledge health list.

The hint is only a reminder: the status is saved either way. Over the REST API, the answer of
`PATCH /api/v1/issues/<KEY>/` carries it in `hints` (code `no_docs_link`), and `specivo_update_issue`
ends with a `Hint:` line that shows how to link a page with `specivo_link`.

![The documentation hint under Status after an issue is resolved](../../assets/img/issue-docs-hint.webp)

## Reassign

Change the **Assignee** to hand the issue to someone else. The new assignee is responsible for it from
then on; add **watchers** if other people still need to follow along. Everyone who watches the issue gets a
[notification](../notifications/index.md) about changes.

An issue can be assigned only to an active member of its project, a service account (agent) that is a member
included. Deactivated members are not offered; an issue already assigned to someone who has since been
deactivated or left the project keeps its assignee until you change it. An agent can assign an issue only to
someone the person it works for can see.

## Edit the subject and description

Click into the **subject** or **description** to fix wording, add detail, or restructure. The
description is [Markdown](../reference/markdown.md), so formatting, code blocks, and `@username`
mentions all work.

The description's **History** includes the original text. After an edit, choose **View changes**
in **Activity** to compare the edited text with the previous version.

## Set % done and other fields

- Nudge **% done** as work progresses (0–100). It moves to 100 when the issue is resolved or closed.
- Adjust **priority**, **category**, **target version**, **sprint**, **start/due dates**, and the
  **estimate** as plans firm up.
- Fill in any [metadata](../metadata/index.md) fields the project defines.

Changing a start or due date of an issue that other issues **follow** first shows which of them would
move, and lets you apply the whole move, change only this issue, or cancel. See
[Rescheduling along precedes](relations.md#rescheduling-along-precedes). In the sidebar a date is
saved when you press Enter or leave the field; moving from the start date straight to the due date
waits for both, so one preview shows the whole change. You need the **Edit issues** permission to
change dates; without it the sidebar shows them as text.

## Change the dates of several issues

In the issue list (the **List** view), tick the issues to change. A toolbar appears above the table
with the number of selected issues; it goes away again when nothing is ticked. Enter a **Start
date**, a **Due date** or both (a blank date is kept), and press **Change dates**. The same preview
dialog shows every issue that would move, the selected ones and their followers; an issue that
follows two of the selected ones moves once. When nothing else would move, the dates are saved at
once. **Change only the selected issues** saves the dates and leaves the followers alone. After the
save the list reloads and says how many issues moved.

!!! note "Comments vs field edits"
    To discuss the work or post an update, add a [comment](comments.md). To record progress on the
    work itself, change the fields. Both end up in the issue's history.

## Move an issue to another project

Sometimes an issue lands in the wrong place — a request filed in your inbox project really belongs to
the team that owns it. The issue detail sidebar has a **Move** card: type the target project's name or
key in the search field and pick it, add an optional note explaining the move, and select **Move
issue**.

![The Move card in the issue sidebar](../../assets/img/issue-move.webp)

The issue keeps its internal identity but takes a **new per-project number** in the target. An issue
that was `INB-1` becomes `HOME-1` once it lands in the `HOME` project. The **old reference still
resolves** — paste `INB-1` anywhere and it redirects to the issue at its new key, so links you shared
earlier don't break.

Moving carries the issue's substance with it. **Preserved:** full history and comments, relations,
attachments, watchers, time entries, [AI usage](../projects/ai-usage.md), and custom
[metadata](../metadata/index.md). Time and AI usage logged on the issue now count in the target
project's reports. **Cleared:** the fixed version, sprint, category, and tags — these belong to the old
project and have no meaning in the new one, so you set them fresh in the target.

!!! note "Only standalone issues can move"
    An issue with a **parent** or its own **subtasks** can't be moved as-is — detach it from the
    hierarchy first, move it, then rebuild the links if you still need them. This keeps a parent and its
    children from being split across projects.

To move an issue you need edit permission in the source project and the right to add issues in the
target. The move is also available to [AI agents](../ai-agents/index.md) over the REST API
(`POST /api/v1/issues/{ref}/move/`) and the `specivo_move_issue` MCP tool — see
[What agents can do](../ai-agents/capabilities.md).

## Everything is recorded

Editing the core fields of an issue — status, assignee, priority, dates, % done, and so on — is logged
in the issue's **history**, with who changed what and when. Nothing is silently overwritten, so you can
always see how an issue got to where it is.

The history shows a changed status, assignee, version or category by name, and a changed
[custom field](../metadata/values.md) under the field's own name. Uploading or deleting a file is
recorded too, as **File report.pdf added** or **File report.pdf deleted** (see
[Attachments](attachments.md#files-in-an-issues-history)).

What you see depends on what you may see:

- A version, category or sprint of a project you cannot open, or a person outside the projects you can
  reach, shows as its id instead of its name.
- A change of parent, or of a relation, that names an issue you cannot see is left out of the history.
  Visitors who are not signed in see no parent, relation or file changes at all.

The REST API (`GET /api/v1/issues/{ref}/?include=journals`) returns the same history. Each change has
`old_name` and `new_name` next to its raw values, and a custom field change has a `field_name`. The
`specivo_list_comments` MCP tool returns the whole change history, with the same names, when you pass
`include_changes=true`. Both follow the visibility rules above.
